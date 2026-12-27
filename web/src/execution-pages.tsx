import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router'
import { ArrowRight, Plus } from 'lucide-react'
import { errorText, type Space, type WorkspaceApi } from './api'
import { Banner } from './spaces'
import { taskHref } from './observation-pages'

type PageProps = { api: WorkspaceApi; space: Space }
type PersonalBinding = { device_id: string; harness: 'OPENCODE' | 'DSH'; revision: number }
type PersonalDevice = Omit<PersonalBinding, 'device_id'> & {
  id: string; name: string; enabled: boolean; paired: boolean
  status: 'ONLINE' | 'OFFLINE' | 'PAIRING' | 'REVOKED'
}
type Pairing = { device: PersonalDevice; pairing_code: string; expires_at: string }
type AgentBase = { id: string; version: string; name: string; runtime_kinds: string[]; sandbox_available?: boolean }
type Agent = {
  id: string; name: string; description: string; revision: number
  base_agent_id: string; base_agent_version: string; instructions: string
  personal_runtime?: PersonalBinding
}
type Instance = { id: string; name: string; kind: string; deployment: string | null; purposes: string[]; status: string }
type RuntimeTarget = { id: string; kind: string; deployment: string; shared: boolean; capabilities: string[] }
type RuntimeBinding = Partial<RuntimeTarget> & {
  id: string; name: string; target_id: string; approved: boolean; enabled: boolean; can_manage: boolean; can_execute: boolean
  last_execution: string | null
  legacy_target?: boolean
  environment: { passed: boolean; checked_at: string; version?: string; code?: string } | null
}
const capabilityLabels: Record<string, string> = {
  general_chat: '普通对话', planning: '规划', text_execution: '文本任务', file_read: '文件读取',
  file_write: '受控写入', streaming: '消息及工具进展', cancel: '平台取消', result_readback: '确认结果读取',
  structured_output: '结构化输出校验',
}
function runtimeName(kind?: string) { return kind === 'DSH' ? 'DeepSeek Harness' : kind === 'OPENCODE' ? 'OpenCode' : kind ?? '目标不可用' }
type Step = { id?: string; task_id?: string; agent_id: string; agent_version: string; runtime_kind: string; instruction: string; result_contract?: string; requires_approval: boolean }
type Template = {
  id: string; version: string; instructions_editable: boolean; requires_ci_input: boolean
  approval_phase: string | null; runtime_purpose: string; fixed_runtime_instance_id: string | null; steps: Step[]
}
type Catalog = { agents: AgentBase[]; templates: Template[] }
type Draft = { name: string; description: string; runtime_instance_id: string | null; external_instruction: string; native_instruction: string }
type Release = {
  version: string; name: string; description: string; requires_ci_input: boolean
  runtime_instance_id: string; approval_phase: string | null; steps: Step[]
  legacy_target?: boolean
}
type Workflow = { id: string; name: string; template_id: string; template_version: string; revision: number | null; draft: Draft | null; versions: Release[] }
type TaskReceipt = { kind: string; status: string; run_id?: string; workflow_run_id?: string; events_url?: string; detail_url?: string }
type GraphRelease = { signal_ci?: boolean; name: string; workflow_id: string; version: string }

function useQuery<T>({ api, space }: PageProps, path: string, enabled = true) {
  const [data, setData] = useState<T>()
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    if (!enabled) return
    setError('')
    const request = new AbortController()
    api.execution<T>(space.id, path, request.signal).then(
      result => { if (!request.signal.aborted) setData(result) },
      failure => { if (!request.signal.aborted) setError(errorText(failure)) },
    )
    return () => request.abort()
  }, [api, space.id, path, revision, enabled])
  return {
    data, setData, error,
    reload: () => { setError(''); setRevision(value => value + 1) },
  }
}

function useMutation({ api, space }: PageProps) {
  const request = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => () => request.current?.abort(), [])

  async function save<T>(path: string, method: string, payload: object, onSuccess: (value: T) => void) {
    if (request.current) return
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setError('')
    try {
      const result = await api.execution<T>(space.id, path, controller.signal, method, payload)
      if (!controller.signal.aborted) onSuccess(result)
    } catch (failure) {
      if (!controller.signal.aborted) setError(errorText(failure))
    } finally {
      request.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }
  return { save, busy, error }
}

function taskUrl(space: Space, selection = '') {
  return `/tasks/new?space=${space.id}${selection}`
}

function Heading({ title, detail, actions }: { title: string; detail: string; actions?: ReactNode }) {
  return <header className="page-heading"><div><h1>{title}</h1><p>{detail}</p></div>{actions}</header>
}

function Loading({ error, retry }: { error?: string; retry: () => void }) {
  return <div className="panel state">
    {error ? <><Banner tone="error">{error}</Banner><button className="button secondary" type="button" onClick={retry}>重新加载</button></>
      : <p role="status">正在加载配置…</p>}
  </div>
}

function EntryList<T extends { id: string; name: string }>({ title, rows, selected, select }: {
  title: string; rows: T[]; selected?: string; select: (id: string) => void
}) {
  return <section className="panel directory">
    <header className="panel-heading"><h2>{title}</h2></header>
    <div className="directory-list execution-directory">{rows.map(row =>
      <button key={row.id} type="button" aria-pressed={selected === row.id} onClick={() => select(row.id)}>
        <strong>{row.name}</strong><ArrowRight size={15} />
      </button>
    )}</div>
    {rows.length === 0 && <p className="muted">暂无可访问配置。</p>}
  </section>
}

function AgentForm(props: PageProps & { agents: AgentBase[]; entry?: Agent; onDone: (agent: Agent) => void }) {
  const { agents, entry, onDone, space } = props
  const [name, setName] = useState(entry?.name ?? '')
  const [description, setDescription] = useState(entry?.description ?? '')
  const [instructions, setInstructions] = useState(entry?.instructions ?? '')
  const [baseId, setBaseId] = useState(entry?.base_agent_id ?? agents[0]?.id ?? '')
  const devices = useQuery<PersonalDevice[]>(props, 'personal-runtime-devices', space.kind === 'PERSONAL')
  const [binding, setBinding] = useState<PersonalBinding | null | undefined>()
  const selectedBinding = binding === undefined ? entry?.personal_runtime : binding
  const base = agents.find(item => item.id === baseId)
  const { save, busy, error } = useMutation(props)

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!base) return
    void save<Agent>(entry ? `agents/${entry.id}` : 'agents', entry ? 'PUT' : 'POST', {
      name, description, instructions, base_agent_id: base.id, base_agent_version: base.version,
      ...(entry && { expected_revision: entry.revision }),
      ...(binding !== undefined && { personal_runtime: binding }),
    }, onDone)
  }

  return <section className="panel">
    <header className="panel-heading"><h2>{entry ? entry.name : '新建 Agent 配置'}</h2>
      {entry && <Link className="button secondary" to={taskUrl(space, `&config=${entry.id}`)}>用此 Agent 创建任务</Link>}
    </header>
    {entry && <p className="muted form-meta">修订 {entry.revision} · {entry.personal_runtime ? runtimeName(entry.personal_runtime.harness) : 'Native'}</p>}
    {error && <Banner tone="error">{error}</Banner>}
    <form className="definition-form" onSubmit={submit}>
      <div><label htmlFor="agent-name">Agent 名称</label><input id="agent-name" value={name} required maxLength={120} onChange={event => setName(event.target.value)} /></div>
      <div><label htmlFor="agent-base">Native 底座</label><select id="agent-base" required value={baseId} onChange={event => setBaseId(event.target.value)}>
        {agents.map(agent => <option key={agent.id} value={agent.id}>{agent.name} · {agent.id} @{agent.version}</option>)}
      </select></div>
      {space.kind === 'PERSONAL' && <div>
        <label htmlFor="agent-device">运行位置</label>
        <select id="agent-device" value={selectedBinding ? `${selectedBinding.device_id}@${selectedBinding.revision}` : ''} onChange={event => {
          const device = devices.data?.find(item => `${item.id}@${item.revision}` === event.target.value)
          setBinding(device ? { device_id: device.id, harness: device.harness, revision: device.revision } : null)
        }}>
          <option value="">部门 Native</option>
          {selectedBinding && !devices.data?.some(item => item.id === selectedBinding.device_id &&
            item.revision === selectedBinding.revision && item.paired && item.enabled) &&
            <option value={`${selectedBinding.device_id}@${selectedBinding.revision}`} disabled>{runtimeName(selectedBinding.harness)} · 已保存的绑定</option>}
          {devices.data?.filter(item => item.paired && item.enabled).map(item =>
            <option key={item.id} value={`${item.id}@${item.revision}`}>{item.name} · {runtimeName(item.harness)} · 绑定修订 {item.revision}</option>)}
        </select>
        {devices.error && <Banner tone="error">{devices.error}</Banner>}
        {selectedBinding && <p className="muted">绑定修订 {selectedBinding.revision} · 文本任务，单任务执行</p>}
      </div>}
      <div><label htmlFor="agent-description">描述</label><input id="agent-description" value={description} maxLength={1000} onChange={event => setDescription(event.target.value)} /></div>
      <div><label htmlFor="agent-instructions">任务指令</label><textarea id="agent-instructions" required rows={6} maxLength={4000}
        value={instructions} onChange={event => setInstructions(event.target.value)} /></div>
      <p className="muted">保存的指令与提交时的任务说明一起作为文本输入。底座仍管理模型、系统指令和工具。</p>
      <button className="button primary" type="submit" disabled={busy || !base}>{busy ? '正在保存…' : '保存 Agent'}</button>
    </form>
  </section>
}

export function AgentsPage(props: PageProps) {
  const { space } = props
  const catalog = useQuery<Catalog>(props, 'execution-catalog')
  const agents = useQuery<Agent[]>(props, 'agents')
  const [selection, setSelection] = useState<string>()
  const [notice, setNotice] = useState('')
  const manage = space.role !== 'MEMBER'
  const entry = agents.data?.find(item => item.id === selection)

  function saved(value: Agent) {
    agents.setData(items => [...(items ?? []).filter(item => item.id !== value.id), value])
    setSelection(value.id)
    setNotice(`已保存「${value.name}」的修订 ${value.revision}。`)
  }

  return <>
    <Heading title="Agent" detail="查看已注册入口，保存 Agent 指令与运行位置。"
      actions={manage && <button className="button primary" type="button" onClick={() => { setSelection('new'); setNotice('') }}><Plus size={16} /> 新建 Agent</button>} />
    {notice && <Banner tone="notice">{notice}</Banner>}
    {catalog.data && <section className="panel catalog-panel">
      <h2>受信 Agent</h2>
      {catalog.data.agents.map(agent => <div className="catalog-item" key={agent.id}>
        <div><strong>{agent.name}</strong><p className="muted identifier">{agent.id} @{agent.version} · {agent.runtime_kinds.join(' / ')} · 文本输入与输出</p></div>
        <Link className="button secondary" to={taskUrl(space)}>创建任务</Link>
      </div>)}
    </section>}
    {catalog.data && agents.data ? <div className="space-grid">
      <EntryList rows={agents.data} title="保存的 Agent" selected={selection} select={id => { setSelection(id); setNotice('') }} />
      {manage && (entry || selection === 'new') ? <AgentForm key={entry ? `${entry.id}:${entry.revision}` : 'new'}
        {...props} agents={catalog.data.agents} entry={entry} onDone={saved} />
        : entry ? <section className="panel">
          <div className="panel-heading"><h2>{entry.name}</h2></div>
          <p className="muted">{entry.description || `${entry.base_agent_id} · 修订 ${entry.revision}`}</p>
          <p className="instructions">{entry.instructions}</p>
          <Link className="button primary" to={taskUrl(space, `&config=${entry.id}`)}>用此 Agent 创建任务</Link>
        </section> : <div className="panel state">选择已保存的 Agent 以查看配置。</div>}
    </div> : <Loading error={catalog.error || agents.error} retry={() => { catalog.reload(); agents.reload() }} />}
  </>
}

function WorkflowForm(props: PageProps & {
  entry: Workflow; template: Template; runtimes: Instance[]; onDone: (workflow: Workflow, notice: string) => void
}) {
  const { entry, template, runtimes, onDone } = props
  const saved = entry.draft!
  const [draft, setDraft] = useState(saved)
  const dirty = Object.keys(saved).some(key => draft[key as keyof Draft] !== saved[key as keyof Draft])
  const { save, busy, error } = useMutation(props)
  const dshWorkflow = template.runtime_purpose === 'DSH_WORKFLOW_CI_ARTIFACT'
  const choices = runtimes.filter(instance => (dshWorkflow ? instance.kind === 'DSH' : instance.purposes.includes(template.runtime_purpose))
    && (!template.fixed_runtime_instance_id || instance.id === template.fixed_runtime_instance_id))
  const update = (key: keyof Draft, value: string) => setDraft(previous => ({ ...previous, [key]: value }))

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const { name, description, runtime_instance_id, external_instruction, native_instruction } = draft
    void save<Workflow>(`workflows/${entry.id}`, 'PUT', {
      expected_revision: entry.revision, name, description, runtime_instance_id: runtime_instance_id || null,
      ...(template.instructions_editable && { external_instruction, native_instruction }),
    }, updated => onDone(updated, '草稿已保存。'))
  }

  function publish() {
    void save<Workflow>(`workflows/${entry.id}/publish`, 'POST', { expected_revision: entry.revision },
      updated => onDone(updated, `已发布版本 ${updated.versions[0].version}。`))
  }

  return <section className="panel">
    <header className="panel-heading"><h2>编辑草稿</h2><span className="role-badge">修订 {entry.revision}</span></header>
    {error && <Banner tone="error">{error}</Banner>}
    <form className="definition-form" onSubmit={submit}>
      <div><label htmlFor="workflow-name">Workflow 名称</label><input id="workflow-name" maxLength={120} required
        value={draft.name} onChange={event => update('name', event.target.value)} /></div>
      <div><label htmlFor="workflow-description">描述</label><input id="workflow-description" maxLength={1000}
        value={draft.description} onChange={event => update('description', event.target.value)} /></div>
      <div><label htmlFor="workflow-runtime">{dshWorkflow ? 'DeepSeek Harness 绑定' : 'OpenCode 实例'}</label><select id="workflow-runtime" value={draft.runtime_instance_id ?? ''}
        onChange={event => update('runtime_instance_id', event.target.value)}>
        <option value="">请选择获准实例</option>
        {choices.map(instance => <option key={instance.id} value={instance.id}>{instance.name} · {instance.deployment}</option>)}
      </select>
      {choices.length === 0 && <p className="muted">当前没有符合此模板用途的运行实例，草稿仍可保存。</p>}</div>
      {template.steps.map((step, index) => {
        const field = step.runtime_kind === 'NATIVE' ? 'native_instruction' : 'external_instruction'
        return <section className="workflow-step" key={step.id}>
          <h3>{index + 1} · {step.runtime_kind}</h3>
          <p className="muted">{step.agent_id} @{step.agent_version} · {step.result_contract}{step.requires_approval && ' · 产物验证后审批'}</p>
          {template.instructions_editable ? <>
            <label htmlFor={field}>{step.runtime_kind} 任务指令</label>
            <textarea id={field} required rows={4} maxLength={4000}
              value={draft[field]} onChange={event => update(field, event.target.value)} />
          </> : <p>{step.instruction}</p>}
        </section>
      })}
      {template.requires_ci_input && <p className="muted">任务输入为 incident_id 和 execution_id。产物路径、结构化输出及下游校验由模板固定。</p>}
      <div className="form-actions">
        <button className="button secondary" type="submit" disabled={busy}>保存草稿</button>
        <button className="button primary" type="button" disabled={busy || dirty || !draft.runtime_instance_id} onClick={publish}>发布版本</button>
      </div>
      {dirty && <p className="muted">保存草稿后可以发布。</p>}
    </form>
  </section>
}

export function WorkflowsPage(props: PageProps) {
  const { space } = props
  const catalog = useQuery<Catalog>(props, 'execution-catalog')
  const workflows = useQuery<Workflow[]>(props, 'workflows')
  const runtimes = useQuery<Instance[]>(props, 'runtime-instances')
  const [selection, setSelection] = useState('')
  const [templateId, setTemplateId] = useState('')
  const [notice, setNotice] = useState('')
  const [chosenRelease, setChosenRelease] = useState('')
  const copy = useMutation(props)
  const entry = workflows.data?.find(item => item.id === selection)
  const selectedTemplate = catalog.data?.templates.find(item => item.id === templateId)
  const editorTemplate = catalog.data?.templates.find(item => item.id === entry?.template_id && item.version === entry.template_version)
  const release = entry?.versions.find(item => item.version === chosenRelease) ?? entry?.versions[0]
  const manage = space.role !== 'MEMBER'

  function saved(value: Workflow, message: string) {
    workflows.setData(items => [value, ...(items ?? []).filter(item => item.id !== value.id)])
    setSelection(value.id)
    setNotice(message)
  }

  function copyTemplate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!selectedTemplate) return
    void copy.save<Workflow>('workflows', 'POST', {
      template_id: selectedTemplate.id, template_version: selectedTemplate.version, name: selectedTemplate.id,
    }, value => { setChosenRelease(''); saved(value, '已复制模板，可以编辑草稿。') })
  }

  return <>
    <Heading title="Workflow" detail="复制受信串行模板，编辑草稿并发布可执行版本。" />
    {notice && <Banner tone="notice">{notice}</Banner>}
    {catalog.data && runtimes.data && workflows.data ? <>
      <section className="panel catalog-panel">
        <header className="panel-heading"><h2>受信模板</h2></header>
        {manage ? <form className="inline-form" onSubmit={copyTemplate}>
          <select aria-label="Workflow 模板" required value={templateId} onChange={event => setTemplateId(event.target.value)}>
            <option value="">选择模板</option>
            {catalog.data.templates.map(item => <option key={item.id} value={item.id}>{item.id} @{item.version}</option>)}
          </select>
          <button type="submit" className="button primary" disabled={copy.busy || !selectedTemplate}><Plus size={16} /> 复制模板</button>
        </form> : <p className="muted">{catalog.data.templates.map(item => item.id).join(' · ')}</p>}
        {copy.error && <Banner tone="error">{copy.error}</Banner>}
      </section>
      <div className="space-grid">
        <EntryList title="空间 Workflow" rows={workflows.data} selected={selection} select={id => { setSelection(id); setChosenRelease(''); setNotice('') }} />
        <div className="space-detail">
          {entry?.draft && editorTemplate && <WorkflowForm key={`${entry.id}:${entry.revision}:${entry.versions.length}`}
            {...props} entry={entry} template={editorTemplate} runtimes={runtimes.data} onDone={saved} />}
          {entry?.draft && !editorTemplate && <Banner tone="error">已有草稿所依赖的受信模板版本不可用。</Banner>}
          <section className="panel">
            <h2>已发布版本</h2>
            {entry && release ? <>
              <label htmlFor="release-version">查看版本</label>
              <select id="release-version" value={release.version} onChange={event => setChosenRelease(event.target.value)}>
                {entry.versions.map(item => <option key={item.version} value={item.version}>版本 {item.version} · {item.name}</option>)}
              </select>
              <p className="instructions">{release.runtime_instance_id} · {release.approval_phase ?? '无审批步骤'}</p>
              {release.steps.map(step => <p className="release-step" key={step.task_id}><strong>{step.runtime_kind} · {step.agent_id} @{step.agent_version}</strong><span className="instructions">{step.instruction}</span></p>)}
              <Link className="button primary" to={taskUrl(space, `&workflow=${entry.id}&version=${release.version}`)}>用此版本创建任务</Link>
            </> : <p className="muted">{entry ? '尚未发布，草稿不可执行。' : '请选择一个 Workflow。'}</p>}
          </section>
        </div>
      </div>
    </> : <Loading error={catalog.error || workflows.error || runtimes.error} retry={() => { catalog.reload(); workflows.reload(); runtimes.reload() }} />}
  </>
}

const purposeLabels: Record<string, string> = {
  AGENT_TEXT: '单 Agent 文本任务', WORKFLOW_TEXT: '文本接力 Workflow', WORKFLOW_CI_ARTIFACT: '受控 CI 产物 Workflow',
}

type McpServer = {
  id: string
  available: boolean
  enabled: boolean
  bound: boolean
  status: string
  tools: { name: string; local_name: string; enabled: boolean; approval_required: boolean; side_effect?: boolean; schema: object | null }[]
}

function McpBindings(props: PageProps) {
  const directory = useQuery<{ can_manage: boolean; servers: McpServer[] }>(props, 'mcp-servers')
  const { save, busy, error } = useMutation(props)
  const [checks, setChecks] = useState<Record<string, { ok: boolean; code?: string; schemas: Record<string, object> }>>({})
  if (!directory.data) return directory.error ? <Loading error={directory.error} retry={directory.reload} /> : null
  if (!directory.data.servers.length) return null
  const manage = directory.data.can_manage
  return <section className="panel">
    <h2>远程 MCP 服务</h2>
    {error && <Banner tone="error">{error}</Banner>}
    {directory.data.servers.map(server => {
      const path = `mcp-servers/${encodeURIComponent(server.id)}`
      const check = checks[server.id]
      const key = [props.space.id, server.id, server.enabled, ...server.tools.filter(tool => tool.enabled).map(tool => tool.name)].join('/')
      return <form className="definition-form" key={key} onSubmit={event => {
        event.preventDefault()
        const values = new FormData(event.currentTarget)
        void save(path, 'PUT', { enabled: values.has('enabled'), tools: values.getAll('tool') }, directory.reload)
      }}>
        <h3>{server.id} · {server.enabled ? '已启用' : '未启用'}</h3>
        <label><input type="checkbox" name="enabled" defaultChecked={server.enabled} disabled={!manage || !server.available} /> 为当前 Space 启用</label>
        {server.tools.map(tool => <details key={tool.name}>
          <summary>{tool.local_name} · {tool.approval_required ? '需审批' : '按平台策略执行'}</summary>
          <label><input type="checkbox" name="tool" value={tool.name} defaultChecked={tool.enabled} disabled={!manage || !server.available} /> 启用工具</label>
          <pre>{JSON.stringify(check?.schemas[tool.name] ?? tool.schema, null, 2)}</pre>
        </details>)}
        {check && <p role="status">{check.ok ? '连接成功，已刷新工具定义' : `连接失败 · ${check.code ?? 'MCP_UNAVAILABLE'}`}</p>}
        <div className="form-actions">
          <button type="button" className="button secondary" disabled={busy || !server.available} onClick={() =>
            void save<typeof check>(`${path}/check`, 'POST', {}, result => {
              if (result) setChecks(current => ({ ...current, [server.id]: result }))
            })}>测试连接并发现工具</button>
          {manage && <button className="button primary" disabled={busy || !server.available}>保存 MCP 绑定</button>}
          {manage && server.bound && <button type="button" className="button secondary" disabled={busy} onClick={() =>
            void save(path, 'DELETE', {}, directory.reload)}>移除 MCP 绑定</button>}
        </div>
      </form>
    })}
  </section>
}

function PersonalRuntimeDevices(props: PageProps) {
  const devices = useQuery<PersonalDevice[]>(props, 'personal-runtime-devices')
  const { save, busy, error } = useMutation(props)
  const [name, setName] = useState('')
  const [harness, setHarness] = useState<PersonalBinding['harness']>('OPENCODE')
  const [pairing, setPairing] = useState<Pairing>()
  const labels = { ONLINE: '在线', OFFLINE: '离线', PAIRING: '等待配对', REVOKED: '已撤销' }

  useEffect(() => {
    if (!pairing) return
    const timer = window.setTimeout(() => setPairing(undefined), Math.max(0, Date.parse(pairing.expires_at) - Date.now()))
    return () => window.clearTimeout(timer)
  }, [pairing])

  return <section className="panel">
    <header className="panel-heading"><h2>个人设备</h2>
      <button className="button secondary" type="button" onClick={devices.reload}>刷新状态</button>
    </header>
    <p className="muted">个人设备支持受信 Harness 的文本任务。设备离线时暂停新任务接入。</p>
    {(error || devices.error) && <Banner tone="error">{error || devices.error}</Banner>}
    <form className="definition-form" onSubmit={event => {
      event.preventDefault()
      void save<Pairing>('personal-runtime-devices', 'POST', { name, harness }, result => {
        setPairing(result)
        setName('')
        devices.reload()
      })
    }}>
      <label htmlFor="personal-device-name">设备名称</label>
      <input id="personal-device-name" required maxLength={120} value={name} onChange={event => setName(event.target.value)} />
      <label htmlFor="personal-device-harness">Harness</label>
      <select id="personal-device-harness" value={harness} onChange={event => setHarness(event.target.value === 'DSH' ? 'DSH' : 'OPENCODE')}>
        <option value="OPENCODE">OpenCode</option>
        <option value="DSH">DeepSeek Harness</option>
      </select>
      <button className="button primary" disabled={busy}>生成配对码</button>
    </form>
    {pairing && <div className="catalog-item">
      <div>
        <strong>{pairing.device.name}的一次性配对码</strong>
        <p>在设备端使用 HTTPS 配对。到期时间 {new Date(pairing.expires_at).toLocaleTimeString()}</p>
        <input aria-label="一次性配对码" readOnly value={pairing.pairing_code} onFocus={event => event.target.select()} />
      </div>
      <button className="button secondary" type="button" onClick={() => setPairing(undefined)}>隐藏配对码</button>
    </div>}
    {devices.data?.map(device => <div key={device.id} className="catalog-item">
      <div>
        <strong>{device.name}</strong>
        <p>{runtimeName(device.harness)} · {labels[device.status]} · 绑定修订 {device.revision}</p>
      </div>
      {device.status !== 'REVOKED' && <div className="form-actions">
        <button className="button secondary" type="button" disabled={busy || (!device.enabled && !device.paired)} onClick={() =>
          void save(`personal-runtime-devices/${device.id}/${device.enabled ? 'disable' : 'enable'}`, 'POST', {}, devices.reload)}>
          {device.enabled ? '禁用' : '启用'}
        </button>
        <button className="button secondary" type="button" disabled={busy} onClick={() =>
          void save<Pairing>(`personal-runtime-devices/${device.id}/rotate`, 'POST', {}, result => {
            setPairing(result)
            devices.reload()
          })}>重新配对</button>
        <button className="button secondary" type="button" disabled={busy} onClick={() => {
          if (!window.confirm(`撤销「${device.name}」的设备凭证？`)) return
          void save(`personal-runtime-devices/${device.id}/revoke`, 'POST', {}, () => {
            if (pairing?.device.id === device.id) setPairing(undefined)
            devices.reload()
          })
        }}>撤销</button>
      </div>}
    </div>)}
  </section>
}

export function RuntimePage(props: PageProps) {
  const runtimes = useQuery<Instance[]>(props, 'runtime-instances')
  const directory = useQuery<{ targets: RuntimeTarget[]; bindings: RuntimeBinding[] }>(props, 'runtime-bindings')
  const [target, setTarget] = useState('')
  const [name, setName] = useState('')
  const { save, busy, error } = useMutation(props)
  const refresh = () => { directory.reload(); runtimes.reload() }
  return <>
    <Heading title="Runtime" detail="查看当前身份可使用的受信实例和已授权用途。" />
    {props.space.kind === 'PERSONAL' && <PersonalRuntimeDevices {...props} />}
    <McpBindings key={props.space.id} {...props} />
    {error && <Banner tone="error">{error}</Banner>}
    {directory.data ? <>
      {directory.data.targets.length > 0 && <section className="panel">
        <h2>绑定 Runtime</h2>
        <form className="definition-form" onSubmit={event => {
          event.preventDefault()
          void save('runtime-bindings', 'POST', { target_id: target, name }, () => { setName(''); refresh() })
        }}>
          <label htmlFor="runtime-target">批准的目标</label>
          <select id="runtime-target" required value={target} onChange={event => setTarget(event.target.value)}>
            <option value="">请选择目标</option>
            {directory.data.targets.map(item => <option key={item.id} value={item.id}>{runtimeName(item.kind)} · {item.id}</option>)}
          </select>
          <label htmlFor="runtime-name">实例名称</label>
          <input id="runtime-name" required maxLength={120} value={name} onChange={event => setName(event.target.value)} />
          <button className="button primary" disabled={busy}>创建绑定</button>
        </form>
      </section>}
      <div className="overview-grid">{directory.data.bindings.map(item =>
        <section className="panel" key={item.id}>
          <header className="panel-heading"><h2>{item.name}</h2><span className="role-badge">{item.enabled ? '已启用' : '已禁用'}</span></header>
          <p>{runtimeName(item.kind)} · {item.kind === 'DSH' ? 'Linux Docker' : item.deployment} · {item.environment?.version ?? '版本待检查'}</p>
          <p>{item.approved ? '已获目标授权' : '目标授权或修订已失效'} · {item.shared ? '与其他已授权 Space 共享工作卷' : '绑定当前 Space'} · {item.can_execute ? '可以创建任务' : '当前不可执行'}</p>
          {item.legacy_target && <Banner tone="notice">此历史目标已停用新执行。请创建合规绑定，已有任务仍可查看。</Banner>}
          <p>{item.environment?.passed ? '环境检查通过' : item.environment ? '环境检查失败' : '尚未检查'}
            {item.environment && ` · ${new Date(item.environment.checked_at).toLocaleString()}`}</p>
          {item.last_execution && <p>最近执行 · {({ SUCCEEDED: '已完成', FAILED: '已失败', CANCELLED: '已取消', UNKNOWN: '待核实', ACTIVE: '执行中', CREATED: '已接纳' } as Record<string, string>)[item.last_execution] ?? item.last_execution}</p>}
          <details><summary>能力与限制</summary>
            <p>{item.capabilities?.map(value => capabilityLabels[value] ?? value).join('、')}</p>
            {item.kind === 'DSH' && <p>仅批准目录可写入。支持平台取消。逐 Prompt 取消、历史 Session 续跑、实时工具审批及完整用量暂不可用。环境检查不运行模型推理。</p>}
          </details>
          {item.can_manage && <form className="definition-form" onSubmit={event => {
            event.preventDefault()
            const value = new FormData(event.currentTarget).get('name')
            void save(`runtime-bindings/${item.id}`, 'PUT', { name: value, enabled: item.enabled }, refresh)
          }}>
            <label htmlFor={`name-${item.id}`}>实例名称</label>
            <input key={item.name} id={`name-${item.id}`} name="name" defaultValue={item.name} required maxLength={120} />
            <div className="form-actions">
            <button className="button secondary" disabled={busy || item.legacy_target}>保存名称</button>
            <button type="button" className="button secondary" disabled={busy || !item.approved || item.legacy_target} onClick={() =>
              void save(`runtime-bindings/${item.id}/check`, 'POST', {}, refresh)}>环境检查</button>
            <button type="button" className="button secondary" disabled={busy || item.legacy_target || (!item.enabled && (!item.approved || !item.environment?.passed))} onClick={() =>
              void save(`runtime-bindings/${item.id}`, 'PUT', { name: item.name, enabled: !item.enabled }, refresh)}>{item.enabled ? '禁用' : '启用'}</button>
            <button type="button" className="button secondary" disabled={busy} onClick={() =>
              void save(`runtime-bindings/${item.id}`, 'DELETE', {}, refresh)}>解除绑定</button>
            </div>
          </form>}
        </section>)}</div>
    </> : <Loading error={directory.error} retry={directory.reload} />}
    {runtimes.data ? <div className="overview-grid">
      {runtimes.data.filter(item => item.status === 'LEGACY_DISABLED').map(item => <section className="panel" key={item.id}>
        <h2>{item.name}</h2><p>历史目标已停用新执行。请在 Agent 或 Workflow 中选择合规 Runtime。</p>
      </section>)}
      {runtimes.data.filter(item => item.status === 'CONFIGURED').map(item => <section className="panel" key={`${item.kind}:${item.id}`}>
        <header className="panel-heading"><h2>{item.name}</h2><span className="role-badge">已配置</span></header>
        <p>{item.kind}{item.deployment && ` · ${item.deployment}`}</p>
        <ul className="runtime-purposes">{item.purposes.map(purpose => <li key={purpose}>{purposeLabels[purpose]}</li>)}</ul>
        {item.deployment === 'MANAGED' && <p className="muted">当前为同机托管模拟。</p>}
      </section>)}
      {!runtimes.data.some(item => item.kind === 'OPENCODE' && item.purposes.includes('AGENT_TEXT')) &&
        <div className="panel state">当前身份没有获准用于普通文本任务的 OpenCode 实例。</div>}
    </div> : <Loading error={runtimes.error} retry={runtimes.reload} />}
  </>
}

function TaskForm(props: PageProps & { catalog: Catalog; agents: Agent[]; runtimes: Instance[]; workflows: Workflow[] }) {
  const [params] = useSearchParams()
  const { catalog, agents, runtimes, workflows } = props
  const [mode, setMode] = useState(params.has('workflow') || params.has('version') ? 'WORKFLOW' : 'AGENT')
  const [workflowId, setWorkflowId] = useState(params.get('workflow') ?? '')
  const [version, setVersion] = useState(params.get('version'))
  const [configId, setConfigId] = useState(params.get('config') ?? '')
  const [runtime, setRuntime] = useState('NATIVE')
  const [instanceId, setInstanceId] = useState('')
  const [input, setInput] = useState('')
  const [sandbox, setSandbox] = useState(false)
  const [sandboxFiles, setSandboxFiles] = useState<Record<string, string>>({})
  const [fileError, setFileError] = useState<string>()
  const [readingFiles, setReadingFiles] = useState(false)
  const [incident, setIncident] = useState('')
  const [execution, setExecution] = useState('')
  const [receipt, setReceipt] = useState<TaskReceipt>()
  const [source, setSource] = useState('')
  const [terms, setTerms] = useState<Record<string, string>>({})
  const [graphApproval, setGraphApproval] = useState(false)
  const [graphName, setGraphName] = useState('')
  const graphId = useRef(crypto.randomUUID())
  const graphs = useQuery<GraphRelease[]>(props, 'workflow-graphs', mode === 'PUBLISHED_GRAPH')
  const [signalCI,setSignalCI]=useState(false)
  const [graphVersion, setGraphVersion] = useState('')
  const published = graphs.data?.find(g => g.version === graphVersion)
  const loop = mode === 'DYNAMIC' || mode === 'GRAPH'
  const publishedAssets = useQuery<Directory>(props, 'assets', loop)
  const [restricted, setRestricted] = useState<Record<string,boolean>>({})
  const availableTargets = [...agents.filter(a=>!a.personal_runtime).map(a=>({...a,version:undefined as AssetVersion|undefined})),
    ...(publishedAssets.data?.versions ?? []).filter(v=>mode==='GRAPH' && v.kind==='AGENT' && v.snapshot.target===props.space.id)
      .map(v=>({id:v.id,name:v.snapshot.name+' · 固定版本',revision:v.number,version:v}))]
  const targets = availableTargets.filter(a => terms[a.id]?.trim()).map(a =>
    ({ config_id: a.version?.asset_id ?? a.id, version_id:a.version?.id, revision: a.revision, contains: terms[a.id].trim() }))
  const key = useRef<{ payload: string; requestId: string } | undefined>(undefined)
  const [timeout, setTimeoutSeconds] = useState('')
  const { save, busy, error } = useMutation(props)
  const config = agents.find(item => item.id === configId)
  const personal = config?.personal_runtime
  const workflow = workflows.find(item => item.id === workflowId)
  const release = version === null ? workflow?.versions[0] : workflow?.versions.find(item => item.version === version)
  const invalidVersion = version !== null && !release
  const base = catalog.agents[0]
  const textInstances = runtimes.filter(item => item.kind === runtime && item.purposes.includes('AGENT_TEXT'))
  const hasRuntime = (kind: string) => base?.runtime_kinds.includes(kind) &&
    runtimes.some(item => item.kind === kind && item.purposes.includes('AGENT_TEXT'))
  const canSubmit = mode === 'PUBLISHED_GRAPH' ? !!published : loop ? (targets.length >= 2 || (mode === "GRAPH" && !!targets[0]?.version_id)) && targets.length <= 6 : mode === 'WORKFLOW' ? !!release && !release.legacy_target : !!base && (!configId || !!config) &&
    (!!personal || runtime === 'NATIVE' || textInstances.some(item => item.id === instanceId))

  const graph = mode === 'GRAPH' ? {
    visits: targets.length, nodes: targets.map((_, i) => ({
      key: 'check' + i, kind: 'agent', agent: 'a' + (i + 1),
      ...(targets[i].version_id && restricted[targets[i].version_id!] ? {tools:[]} : {}), approval: graphApproval && i === 0,
      default: {target: i + 1 === targets.length ? 'SUCCESS' : 'check' + (i + 1)}
    }))
  } : undefined

  function publishGraph() {
    void save<GraphRelease>('workflow-graphs/publish', 'POST', {
      kind: 'GRAPH', signal_ci:signalCI, name: graphName, workflow_id: graphId.current, goal: input, targets, graph
    }, release => { setGraphVersion(release.version); setMode('PUBLISHED_GRAPH'); graphs.reload() })
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!canSubmit || busy || receipt || (mode === 'AGENT' && !personal && sandbox && runtime === 'NATIVE' && (readingFiles || fileError))) return
    const fields = new FormData(event.currentTarget)
    const payload = mode === 'PUBLISHED_GRAPH' && published ? {kind: mode, workflow_id: published.workflow_id, version: graphVersion, source,
        ...(published.signal_ci ? {ci:{job_id:Number(fields.get('job')),cluster:fields.get('cluster'),revision:fields.get('revision')}} : {})}
      : loop ? {kind: mode, source, goal: input, targets, graph: graphApproval || targets.some(t=>t.version_id) ? graph : undefined} : mode === 'WORKFLOW' && release && workflow ? {
      kind: mode, workflow_id: workflow.id, version: release.version,
      ...(release.requires_ci_input && { incident_id: incident.trim(), execution_id: execution.trim() }),
    } : {
      kind: 'AGENT', runtime_kind: personal?.harness ?? runtime, input,
      ...(config ? { config_id: config.id, expected_revision: config.revision } : { agent_id: base.id, agent_version: base.version }),
      ...(!config && runtime !== 'NATIVE' && { runtime_instance_id: instanceId }),
      ...(timeout && { timeout_seconds: Number(timeout) }),
      ...(!personal && runtime === 'NATIVE' && sandbox && base.sandbox_available && { sandbox: true, sandbox_files: sandboxFiles }),
    }
    const serialized = JSON.stringify(payload)
    if (key.current?.payload !== serialized) key.current = { payload: serialized, requestId: crypto.randomUUID() }
    void save<TaskReceipt>('tasks', 'POST', { ...payload, request_id: key.current.requestId }, setReceipt)
  }

  async function loadSandboxFiles(files: FileList | null) {
    const selection = Array.from(files ?? [])
    setReadingFiles(true)
    setFileError(undefined)
    setSandboxFiles({})
    try {
      if (selection.length > 4 || new Set(selection.map(file => file.name.toLowerCase())).size !== selection.length ||
        selection.some(file => file.size > 16_384 || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(file.name))) {
        throw new Error('invalid files')
      }
      const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true })
      setSandboxFiles(Object.fromEntries(await Promise.all(selection.map(async file =>
        [file.name, decoder.decode(await file.arrayBuffer())] as const))))
    } catch {
      setFileError('请选择最多 4 个文件名不重复的 UTF-8 文件，每个不超过 16 KiB。')
    } finally {
      setReadingFiles(false)
    }
  }

  return <section className="panel task-panel">
    {receipt ? <>
      <Banner tone="notice">任务已由服务端接纳。</Banner>
      <dl className="facts">
        <div><dt>{receipt.kind === 'AGENT' ? 'Run ID' : 'WorkflowRun ID'}</dt><dd className="identifier">{receipt.run_id ?? receipt.workflow_run_id}</dd></div>
        <div><dt>当前状态</dt><dd>{receipt.status}</dd></div>
        <div><dt>查询接口</dt><dd className="identifier">{receipt.events_url ?? receipt.detail_url}</dd></div>
      </dl>
      <Link className="button primary task-reset" to={taskHref(receipt.kind, (receipt.run_id ?? receipt.workflow_run_id)!, props.space.id)}>查看任务详情</Link>
      <button className="button secondary task-reset" type="button" onClick={() => { key.current = undefined; setReceipt(undefined) }}>再创建一个任务</button>
    </> : <>
      {error && <Banner tone="error">{error}</Banner>}
      <form className="definition-form" onSubmit={submit}>
        <div><label htmlFor="task-kind">任务类型</label><select id="task-kind" value={mode} onChange={event => setMode(event.target.value)}>
          <option value="AGENT">单 Agent</option><option value="WORKFLOW">Workflow</option>
          <option value="DYNAMIC">动态任务 · 材料核验</option><option value="GRAPH">顺序核验</option>
          <option value="PUBLISHED_GRAPH">已发布固定图</option>
        </select></div>
        {mode === 'PUBLISHED_GRAPH' ? <>
          <label>固定图版本<select value={graphVersion} onChange={e => setGraphVersion(e.target.value)}>
            <option value="">请选择已发布版本</option>
            {graphs.data?.map(g => <option key={g.version} value={g.version}>{g.name} · {g.version.slice(0, 12)}</option>)}
          </select></label>
          {published?.signal_ci && <>
            <label>TaskMesh CI Job<input required name="job" type="number" min="1"/></label>
            <label>故障簇摘要<input required name="cluster" pattern="[a-f0-9]{64}"/></label>
            <label>簇修订摘要<input required name="revision" pattern="[a-f0-9]{64}"/></label>
          </>}
          {graphs.error && <Banner tone="error">{graphs.error}</Banner>}
          <label>只读材料<textarea required rows={7} maxLength={4000} value={source} onChange={e => setSource(e.target.value)} /></label>
        </> : loop ? <>
          <label>核验目标<input required maxLength={4000} value={input} onChange={e => setInput(e.target.value)} /></label>
          {mode === 'GRAPH' && props.space.role !== 'MEMBER' && <>
            <label><input type="checkbox" checked={graphApproval} onChange={e => setGraphApproval(e.target.checked)} />首步需发起人审批（限空间管理员或所有者）</label>
            <label><input type="checkbox" checked={signalCI} onChange={e=>setSignalCI(e.target.checked)} />TaskMesh 信号调查（单个固定版本、只读来源和团队技能）</label>
            <label>固定图名称<input maxLength={120} value={graphName} onChange={e => setGraphName(e.target.value)} /></label>
            <button type="button" className="button secondary" disabled={!canSubmit || busy || !input.trim() || !graphName.trim()}
              onClick={publishGraph}>发布固定图（不含材料）</button>
          </>}
          <label>只读材料<textarea required rows={7} maxLength={4000} value={source} onChange={e => setSource(e.target.value)} /></label>
          <p>为 2 至 6 个 Native Agent 分别填写关键词，固定图也可以仅选一个正式版本。每个 Agent 需引用包含该词的完整原文行。留空的 Agent 不参与。</p>
          {mode==='GRAPH' && <p>仅 Native 固定图。最近 50 项版本，未列出的版本不会替换已有引用。个人设备、写工具和外部 Runtime 不可用。</p>}
          {availableTargets.map(a => <div key={a.id}><label>{a.name} · 修订 {a.revision}
            <input maxLength={120} value={terms[a.id] ?? ''} onChange={e => setTerms({...terms, [a.id]: e.target.value})} />
          </label>{a.version && <>
            <small>{a.version.id} · Skill {Object.keys(a.version.snapshot.skills ?? {}).join('、') || '无'} · 只读 MCP {Object.keys(a.version.snapshot.tools ?? {}).join('、') || '无'}</small>
            <label><input type="checkbox" checked={!!restricted[a.id]} onChange={e=>setRestricted({...restricted,[a.id]:e.target.checked})}/>本步骤禁用所有工具及 Skill</label>
          </>}</div>)}
          {availableTargets.length < 2 && !availableTargets[0]?.version && <Link to={`/agents?space=${props.space.id}`}>请先配置两个 Native Agent</Link>}
        </> : mode === 'AGENT' ? <>
          <div><label htmlFor="task-agent">选择 Agent</label><select id="task-agent" value={configId}
            onChange={event => { setConfigId(event.target.value); setRuntime('NATIVE') }}>
            <option value="">注册入口 · {base?.id} @{base?.version}</option>
            {agents.map(item => <option key={item.id} value={item.id}>{item.name} · 修订 {item.revision}</option>)}
          </select></div>
          {!personal && <div><label htmlFor="task-runtime">Runtime</label><select id="task-runtime" value={runtime} onChange={event => { setRuntime(event.target.value); setInstanceId('') }}>
            <option value="NATIVE">Native</option><option value="OPENCODE" disabled={!!configId || !hasRuntime('OPENCODE')}>OpenCode</option>
            <option value="DSH" disabled={!!configId || !hasRuntime('DSH')}>DeepSeek Harness</option>
          </select>
          {configId && <p className="muted">已保存的 Agent 配置使用 Native。</p>}</div>}
          {personal && <p>个人 {runtimeName(personal.harness)} · 绑定修订 {personal.revision}</p>}
          {!personal && runtime !== 'NATIVE' && <div><label htmlFor="task-instance">{runtimeName(runtime)} 实例</label><select id="task-instance" value={instanceId} required onChange={event => setInstanceId(event.target.value)}>
            <option value="">请选择实例</option>
            {textInstances.map(item => <option key={item.id} value={item.id}>{item.name} · {item.deployment}</option>)}
          </select></div>}
          {!personal && runtime === 'NATIVE' && base?.sandbox_available && <div>
            <label><input type="checkbox" checked={sandbox} onChange={event => setSandbox(event.target.checked)} /> 使用 Sandbox</label>
            {sandbox && <>
              <label htmlFor="sandbox-files">任务文件（可选）</label>
              <input id="sandbox-files" type="file" multiple disabled={readingFiles}
                onChange={event => void loadSandboxFiles(event.target.files)} />
              {fileError && <Banner tone="error">{fileError}</Banner>}
              <p className="muted">最多 4 个 UTF-8 文件，每个不超过 16 KiB。</p>
            </>}
          </div>}
          <div><label htmlFor="task-input">任务说明</label><textarea id="task-input" required rows={6} maxLength={4000} value={input} onChange={event => setInput(event.target.value)} /></div>
          <div><label htmlFor="task-timeout">超时秒数（可选）</label><input id="task-timeout" type="number" min={1} max={120} value={timeout}
            onChange={event => setTimeoutSeconds(event.target.value)} /></div>
        </> : <>
          <div><label htmlFor="task-workflow">已发布 Workflow</label><select id="task-workflow" required value={workflowId}
            onChange={event => { setWorkflowId(event.target.value); setVersion(invalidVersion ? '' : null) }}>
            <option value="">请选择发布的 Workflow</option>
            {workflows.filter(item => item.versions.length > 0).map(item => <option key={item.id} value={item.id}>{item.versions[0].name}</option>)}
          </select></div>
          {invalidVersion && <Banner tone="error">{version ? `指定的发布版本「${version}」不可用，请选择有效版本。` : '请选择有效的发布版本。'}</Banner>}
          {workflow && workflow.versions.length > 0 && <div><label htmlFor="task-version">发布版本</label>
            <select id="task-version" required aria-invalid={invalidVersion} value={release?.version ?? ''} onChange={event => setVersion(event.target.value)}>
            {invalidVersion && <option value="" disabled>请选择有效版本</option>}
            {workflow.versions.map(item => <option key={item.version} value={item.version}>版本 {item.version}</option>)}
          </select></div>}
          {release && <>
          <p className="muted">绑定实例 {release.runtime_instance_id}</p>
          {release.legacy_target && <Banner tone="notice">此历史版本已禁止新执行。请重新配置合规 Runtime 并发布新版本。</Banner>}
          {release.requires_ci_input && <>
            <div><label htmlFor="incident-id">Incident ID</label><input id="incident-id" required value={incident} onChange={event => setIncident(event.target.value)} /></div>
            <div><label htmlFor="execution-id">Execution ID</label><input id="execution-id" required value={execution} onChange={event => setExecution(event.target.value)} /></div>
          </>}</>}
        </>}
        <button type="submit" className="button primary" disabled={busy || !canSubmit ||
          (mode === 'AGENT' && !personal && runtime === 'NATIVE' && sandbox && (readingFiles || !!fileError))}>{busy ? '正在提交…' : '提交任务'}</button>
      </form>
    </>}
  </section>
}

export function TasksPage(props: PageProps) {
  const [params] = useSearchParams()
  const catalog = useQuery<Catalog>(props, 'execution-catalog')
  const agents = useQuery<Agent[]>(props, 'agents')
  const runtimes = useQuery<Instance[]>(props, 'runtime-instances')
  const workflows = useQuery<Workflow[]>(props, 'workflows')
  return <>
    <Heading title="创建任务" detail={`当前空间 · ${props.space.name}`} />
    {catalog.data && agents.data && runtimes.data && workflows.data
      ? <TaskForm key={JSON.stringify([params.get('workflow'), params.get('version')])}
          {...props} catalog={catalog.data} agents={agents.data} runtimes={runtimes.data} workflows={workflows.data} />
      : <Loading error={catalog.error || agents.error || runtimes.error || workflows.error}
        retry={() => { catalog.reload(); agents.reload(); runtimes.reload(); workflows.reload() }} />}
  </>
}


type AssetVersion = {
  id: string; asset_id: string; number: number; digest: string; kind: 'SKILL' | 'AGENT'
  snapshot: {name: string; description?: string; content?: Record<string,string>; target?: string; skills?: object; tools?: object}
}
type AssetRoute = {logical:string; selected?:string; generation:number; role:string; stable?:string; canary?:string; enabled?:boolean; members?:string[]; history?:string[]}
type Candidate = {candidate:AssetVersion; active:boolean; evaluation:{status?:string; runs?:Record<string,string>; reasons?:string[]; gate_id?:string; cases?:unknown[]}}
type Directory = { routes:AssetRoute[]; candidates:Candidate[]; versions: AssetVersion[]; reviews: {id:string; state:string; candidate:AssetVersion; history:unknown}[] }

type FailureReview = {item:string;result?:string;issue:string;case?:{entity_id:string};target?:{version:string;entity_id:string}}
type QualityRun = {
  skills:string[]; run:string; version:string; logical:string; role:string; sample:string; status:string; business:string
  seconds:number|null; started:string; tools:number; tool_failures:number; retries:number; calls:number; measured:number
  denied:number; approval_denied:number; technical_failure:boolean; timed_out:boolean; tokens:number|null; reasons:string[]
  current_observation:string|null; current_result:string|null
  evidence:{id:string;input:string;answer:string;criteria:string}[]
  quality:{outcome:string;verdict:string;reason:string}[]
  deliveries:({reviews?:Record<string,FailureReview>}|null)[]
}

function QualityPanel(props:PageProps) {
  const [filter,setFilter]=useState('')
  const [cursor,setCursor]=useState('')
  const [selected,setSelected]=useState('')
  const q=useQuery<{available:boolean;items:QualityRun[];next?:string}>(props,'run-quality?'+filter+cursor)
  const action=useMutation(props)
  const items=q.data?.items??[]
  const groups=new Map<string,QualityRun[]>()
  for(const row of items){
    const key=[row.version,row.role,row.sample].join(' · ')
    groups.set(key,[...(groups.get(key)??[]),row])
  }
  const ratio=(a:number,b:number)=>b?(100*a/b).toFixed(1)+'%':'—'
  const row=items.find(x=>x.run===selected)
  const ev=row?.current_observation?row.evidence.find(x=>x.id===row.current_observation):row?.evidence[0]
  const sampled=items.filter(i=>i.sample==='RANDOM'||i.sample==='TARGETED').length
  const none=items.filter(i=>i.sample==='NONE').length
  const submit=(verb:string,data:object)=>void action.save('run-quality/'+selected+'/'+verb,'POST',data,q.reload)
  return <details>
    <summary>版本质量与失败回流</summary>
    <form onSubmit={event=>{
      event.preventDefault()
      const params=new URLSearchParams()
      new FormData(event.currentTarget).forEach((v,k)=>{if(v)params.set(k,['since','until'].includes(k)?new Date(String(v)).toISOString():String(v))})
      setFilter(params.toString());setCursor('');setSelected('');q.reload()
    }}>
      <label>Agent 逻辑 ID<input name="logical"/></label><label>执行版本<input name="version"/></label>
      <label>Skill 版本<input name="skill"/></label>
      <label>开始<input type="datetime-local" name="since"/></label><label>截止<input type="datetime-local" name="until"/></label>
      <select name="role" aria-label="流量"><option value="">所有流量</option><option>STABLE</option><option>CANARY</option></select>
      <select name="source" aria-label="样本来源"><option value="">全部来源</option><option>RANDOM</option><option>TARGETED</option><option>NONE</option></select>
      <button>查询质量</button>
    </form>
    <p role="alert">{action.error||q.error||(q.data&&!q.data.available?'部分或全部运行当前无法核验，未知项未计入抽样。':'')}</p>
    <p>本页 {items.length} 次运行，按版本、角色和来源分组。定向样本不代表全量，— 表示无数据。</p>
    <p>本页确认抽样 {sampled} · 确认未抽样 {none} · 无法核验 {items.length-sampled-none}</p>
    {q.data?.next && !items.length && <p>本页没有匹配记录，仍有后续运行。请继续查询下一页。</p>}
    {[...groups].map(([k,rs])=>{
      const end=rs.filter(r=>r.seconds!==null)
      const judged=rs.filter(r=>['PASS','FAIL'].includes(r.business))
      const sum=(f:(r:QualityRun)=>number)=>rs.reduce((n,r)=>n+f(r),0)
      const rate=(f:(r:QualityRun)=>boolean)=>ratio(end.filter(f).length,end.length)
      return <article key={k}><strong>{k}</strong>
        <p>运行 {rs.length} · 活动 {rs.length-end.length} · 终态 {end.length} · 完成 {rate(r=>r.status==='SUCCEEDED')} · 技术失败 {rate(r=>r.technical_failure)} · 超时 {rate(r=>r.timed_out)} · 取消 {rate(r=>r.status.startsWith('CANCEL'))} · UNKNOWN {rs.filter(r=>r.status==='UNKNOWN').length}</p>
        <p>抽样 {rs.filter(r=>r.sample==='RANDOM'||r.sample==='TARGETED').length} · 业务成功 {ratio(judged.filter(r=>r.business==='PASS').length,judged.length)} · 业务失败 {judged.filter(r=>r.business==='FAIL').length} · 可判定覆盖 {ratio(judged.length,end.length)} · 工具失败 {ratio(sum(r=>r.tool_failures),sum(r=>r.tools))} · 审批拒绝 {sum(r=>r.approval_denied)} · 权限拒绝 {sum(r=>r.denied)}</p>
        <p>已知 Token {sum(r=>r.measured)?sum(r=>r.tokens??0):'—'} · 调用覆盖 {ratio(sum(r=>r.measured),sum(r=>r.calls))} · 平均秒数 {end.length?(sum(r=>r.seconds??0)/end.length).toFixed(2):'—'} · 重试 {sum(r=>r.retries)}</p>
        {rs.map(r=><button key={r.run} onClick={()=>setSelected(r.run)}>运行详情 {r.run} · {r.status} / {r.business}</button>)}
      </article>
    })}
    {q.data?.next&&<button onClick={()=>setCursor('&before='+q.data?.next)}>下一页</button>}
    {row&&<article key={selected}><h3>异常与运行证据</h3>
      <p>{row.started} · {row.logical} / {row.version} · {row.run} · {row.seconds} 秒 · 已加载 Skill {row.skills.join(", ")||"无"}</p>
      <p>{row.quality.map(x=>[x.outcome,x.verdict,x.reason].join(' ')).join(' · ')}</p>
      <p>{ev?.input?[ev.input,ev.answer,ev.criteria].join(' / '):'暂无授权正文'}</p>
      <button disabled={action.busy} onClick={()=>submit('negative',{})}>负反馈</button>
      {props.space.can_manage_members&&[...row.reasons,...(row.business==='FAIL'&&ev?.input&&row.current_result?['JUDGE_FAIL']:[])].map(issue=>{
        const review=row.deliveries.map(d=>d?.reviews?.[issue]).find(v=>v&&(issue!=='JUDGE_FAIL'||v.result===row.current_result))
        const request=issue==='JUDGE_FAIL'?{issue,result:row.current_result}:{issue}
        return <div key={issue}>{issue} {review?<>
          <span>候选 {review.item}</span>
          {review.case?<p>已发布 Case {review.case.entity_id} · 回归集 {review.target?.entity_id} / {review.target?.version} · 来源 {row.run}</p>:
            ev?.input&&<form onSubmit={e=>{e.preventDefault();submit('review',{...request,expected:new FormData(e.currentTarget).get('expected')})}}>
              <label>确认期望 {issue}<input required name="expected"/></label>
              <button disabled={action.busy}>确认并发布回归集 {issue}</button>
            </form>}
        </>:<button disabled={action.busy} onClick={()=>submit('review',request)}>创建候选 {issue}</button>}</div>
      })}
    </article>}
  </details>
}

export function AssetsPage({api, space}: PageProps) {
  const personal = space.kind === 'PERSONAL'
  const [teams, setTeams] = useState<Space[]>([])
  const [team, setTeam] = useState('')
  const [message, setMessage] = useState('')
  const [run, setRun] = useState('')
  const [input, setInput] = useState('')
  const [editing, setEditing] = useState<AssetVersion>()
  const [refresh, setRefresh] = useState(0)
  const [filter, setFilter] = useState('')
  const [lookup, setLookup] = useState('')
  const [host,setHost]=useState('')
  const [members, setMembers] = useState('')
  const [reason, setReason] = useState('')
  const local = useQuery<Directory>({api,space}, 'assets'+lookup)
  const agents = useQuery<Agent[]>({api,space}, 'agents', personal)
  const target = teams.find(t => t.id === team) ?? space
  const deps = useQuery<Directory>({api,space:target}, 'assets?refresh='+refresh)
  const tools = useQuery<{servers:McpServer[]}>({api,space:target}, 'mcp-servers', personal)
  const {busy,error,save} = useMutation({api,space})
  const publish = useMutation({api,space:target})
  useEffect(() => {
    const c = new AbortController()
    api.spaces(c.signal).then(rows => setTeams(rows.filter(t => t.kind === 'TEAM')), e => setMessage(errorText(e)))
    return () => c.abort()
  }, [api])
  function done() { local.reload(); setRefresh(x => x+1); setMessage('已保存，版本列表已刷新') }
  const content = editing?.snapshot.content
  return <section className="panel">
    <h2>资产发布</h2>
    {!personal&&<QualityPanel key={space.id} api={api} space={space}/>}
    <p role="status">{error || publish.error || local.error || deps.error || tools.error || message}</p>
    {personal && <>
      <form key={editing?.id ?? 'new'} onSubmit={e => {
        e.preventDefault()
        const f = new FormData(e.currentTarget)
        let references
        try { references = JSON.parse(String(f.get('references'))) } catch { setMessage('请检查引用文件 JSON'); return }
        void save('assets','POST',{...Object.fromEntries(f), references, asset_id:editing?.asset_id, expected_revision:editing?.number}, done)
      }}>
        <h3>Skill 文本版本</h3>
        <label>Skill 标识<input required name="name" defaultValue={editing?.snapshot.name}/></label>
        <label>简述<input required name="description" defaultValue={editing?.snapshot.description}/></label>
        <label>方法正文<textarea required name="body" defaultValue={content?.['SKILL.md'].split('\n---\n').slice(1).join('\n---\n')}/></label>
        <label>引用文件 JSON（references/文件名.md → 正文）<textarea name="references" defaultValue={JSON.stringify(Object.fromEntries(Object.entries(content ?? {}).filter(([k])=>k!=='SKILL.md')))}/></label>
        <button className="button primary" disabled={busy}>保存 Skill 版本</button>
        {editing && <button type="button" onClick={()=>setEditing(undefined)}>退出编辑</button>}
      </form>
      <label>依赖和发布目标<select value={team} onChange={e=>setTeam(e.target.value)}><option value="">本人调试</option>
        {teams.map(t=><option key={t.id} value={t.id}>{t.name}</option>)}</select></label>
      <form key={team} onSubmit={e=>{
        e.preventDefault()
        const f=new FormData(e.currentTarget)
        const agent=agents.data?.find(a=>a.id===f.get('agent'))
        if(agent) void save('assets','POST',{config_id:agent.id, expected_revision:agent.revision, target_space:team||null,
          skills:f.getAll('skills'), tools:f.getAll('tools').map(x=>JSON.parse(String(x)))},done)
      }}>
        <h3>固定 Native Agent</h3>
        <label>个人草稿<select required name="agent">{agents.data?.filter(a=>!a.personal_runtime && a.base_agent_id==='core_router').map(a=><option key={a.id} value={a.id}>{a.name} · r{a.revision}</option>)}</select></label>
        {deps.data?.versions.filter(v=>v.kind==='SKILL').map(v=><label key={v.id}><input type="checkbox" name="skills" value={v.id}/>{v.snapshot.name} v{v.number}</label>)}
        {tools.data?.servers.filter(s=>s.enabled).map(s=>s.tools.filter(t=>t.enabled && t.schema && !t.side_effect).map(t=>
          <label key={s.id+t.name}><input type="checkbox" name="tools" value={JSON.stringify([s.id,t.name])}/>{s.id} / {t.name}</label>))}
        <button className="button primary" disabled={busy}>冻结 Agent 版本</button>
      </form>
    </>}
    {!personal && <>
      <h3>候选评测与质量门禁</h3>
      {local.data?.candidates.filter(c=>c.active).map(({candidate:v,evaluation:q})=><article key={v.id} data-candidate={v.id}>
        <strong>{v.snapshot.name} · v{v.number} · {q.status ? '历史回执 '+q.status+'（放量前实时核验）' : '已授权'}</strong>
        <p>{v.id} · {q.gate_id || '尚无门禁回执'} {q.reasons?.join(' / ')}</p>
        {Object.entries(q.runs || {}).map(([side,id])=><Link key={side} to={'/evaluations?space='+space.id+'&evalRun='+id}>{side==='identity'?'候选':'基线'}报告 · {id} </Link>)}
        {q.cases && <details><summary>逐案结果</summary><pre>{JSON.stringify(q.cases,null,2)}</pre></details>}
        {space.can_manage_members && <><button disabled={busy} onClick={()=>void save('assets/'+v.id+'/evaluations/'+crypto.randomUUID(),'POST',{},done)}>发起候选评测</button>
          <button disabled={busy || !q.runs?.identity} onClick={()=>void save('assets/'+v.id+'/gate','POST',{},done)}>核验质量门禁</button></>}
      </article>)}
      <h3>生效版本</h3>
      {local.data?.routes.map(r=><article key={r.logical}>
        <p>{r.logical} · 第 {r.generation} 代 · 本人 {r.selected ? r.role+' '+r.selected : '尚未上线'}</p>
        {space.can_manage_members && <p>稳定 {r.stable || '暂无'} · 灰度 {r.canary || '暂无'} {r.enabled?'已启用':'停用'} · {r.members?.join(', ')}</p>}
      </article>)}
      {space.can_manage_members && <><label>灰度成员 UUID（逗号分隔）<input value={members} onChange={e=>setMembers(e.target.value)}/></label>
      <label>变更原因<input value={reason} onChange={e=>setReason(e.target.value)}/></label></>}
    </>}
    <h3>版本与依赖</h3>
    <label>版本或逻辑资产 UUID<input value={filter} onChange={e=>setFilter(e.target.value.trim())}/></label>
    <button onClick={()=>setLookup(filter?'?version='+encodeURIComponent(filter):'')}>精确查找</button>
    <button onClick={()=>setLookup(filter?'?logical='+encodeURIComponent(filter):'')}>版本历史</button>
    {lookup.startsWith('?logical=') && local.data?.versions.length===50 && <button onClick={()=>setLookup(lookup.split('&')[0]+'&before='+local.data?.versions[49].number)}>更早版本</button>}
    <label>运行输入<textarea value={input} onChange={e=>setInput(e.target.value)}/></label>
    {run && <Link to={taskHref('AGENT',run,space.id)}>查看任务详情</Link>}
    {local.data?.versions.map(v=><article key={v.id} data-version={v.id}>
      <details><summary>{v.kind} · {v.snapshot.name} v{v.number}</summary><pre>{JSON.stringify(v,null,2)}</pre></details>
      {personal && v.kind==='SKILL' && <button onClick={()=>setEditing(v)}>编辑新版本</button>}
      {personal && team && (!v.snapshot.target || v.snapshot.target===team) && <>
        <button disabled={publish.busy} onClick={()=>void publish.save('assets/'+v.id+'/authorization?enabled=true','POST',{},done)}>授权团队评测</button>
        <button disabled={publish.busy} onClick={()=>void publish.save('assets/'+v.id+'/authorization?enabled=false','POST',{},done)}>撤回授权</button>
        <button disabled={publish.busy} onClick={()=>void publish.save('publications','POST',{candidate:v.id,request_id:crypto.randomUUID()},done)}>提交团队审核</button>
      </>}
      {!personal && space.can_manage_members && (Object.entries({claim:'认领存量',canary:'设置灰度',pause:'暂停灰度',resume:'恢复灰度',promote:'提升稳定',rollback:'回滚',revoke:'紧急撤销'})).map(([action,label])=>
        <button key={action} disabled={busy || !reason.trim()} onClick={()=>void save('asset-routes','POST',{version:v.id,action,reason,
          request_id:crypto.randomUUID(), generation:local.data?.routes.find(r=>r.logical===v.asset_id)?.generation??0,
          members:action==='canary'?members.split(',').map(x=>x.trim()).filter(Boolean):[]},done)}>{label}</button>)}
      {!personal && v.kind==='SKILL' && local.data?.routes.some(r=>r.selected===v.id&&r.role==='CANARY') && <>
        <label>已评测代表 Agent UUID<input value={host} onChange={e=>setHost(e.target.value)}/></label>
        <button disabled={busy||!input.trim()||!host.trim()} onClick={()=>void save<TaskReceipt>('tasks','POST',{kind:'AGENT',request_id:crypto.randomUUID(),asset_version:host,skill_trial:v.id,input,runtime_kind:'NATIVE'},r=>setRun(r.run_id!))}>试用灰度 Skill</button>
      </>}
      {v.snapshot.target===space.id && (personal || local.data?.routes.some(r=>r.selected===v.id)) && <button disabled={busy || !input.trim()} onClick={()=>void save<TaskReceipt>('tasks','POST',{kind:'AGENT',request_id:crypto.randomUUID(),asset_version:v.id,input,runtime_kind:'NATIVE'},r=>setRun(r.run_id!))}>运行此版本</button>}
    </article>)}
    {local.data?.reviews.map(r=><article key={r.id} data-review={r.candidate.id}>
      <details><summary>审核 · {r.candidate.snapshot.name} · {r.state}</summary><pre>{JSON.stringify(r,null,2)}</pre></details>
      {(r.state==='PENDING_REVIEW'?['approve','reject']:[]).map(action=>
        <button disabled={busy} key={action} onClick={()=>void save('publications/'+r.id+'/'+action,'POST',{},done)}>{action==='approve'?'批准发布':action==='reject'?'拒绝':'撤销'}</button>)}
    </article>)}
  </section>
}
