import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError, errorText, type Space, type WorkspaceApi } from './api'
import { Banner } from './spaces'
import { RunEvents, useRunFeed } from './task-events'

type SessionItem = { id: string; title: string }
type Attachment = { id: string; name: string; digest: string }
type Citation = { id: string; label: string; excerpt: string; document_id: string; chunk_id: string; page?: number }
type Turn = { run_id: string; input: string; output?: string; status: string; error_code?: string; total_tokens?: number;
  attachment_ids?: string[]; citations?: Citation[]; use_knowledge?: boolean }
type Session = SessionItem & {
  status: 'ACTIVE' | 'SUSPENDED'; idle_deadline: string | null; turns: Turn[]; next_before: string | null
  state_at: string
  model_profile: string
  knowledge_enabled: boolean
}
const statusLabels: Record<string, string> = {
  PENDING: '执行中或等待接纳', UNKNOWN: '执行结果待确认', FAILED: '执行失败',
  CANCELLED: '已取消', REJECTED: '接纳未完成', SUCCEEDED: '已完成',
}

function LiveTurn({ api, runId, onSettled, onRevoked }: {
  api: WorkspaceApi; runId: string; onSettled: () => void; onRevoked: () => void
}) {
  const feed = useRunFeed({ api, runId, active: true, onTerminal: onSettled, onRevoked })
  const [decided, setDecided] = useState<Record<string, string>>({})
  const [pending, setPending] = useState('')
  const [error, setError] = useState('')
  const approvalScope = useRef<AbortController | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    approvalScope.current = controller
    return () => controller.abort()
  }, [runId])
  async function decide(id: string, digest: string, action: 'approve' | 'reject') {
    const signal = approvalScope.current?.signal
    if (!signal || pending) return
    setPending(id); setError('')
    try {
      const result = await api.toolApproval(runId, id, action, digest, signal)
      if (!signal.aborted) setDecided(previous => ({ ...previous, [id]: result.effective_status }))
    } catch (failure) { if (!signal.aborted) setError(errorText(failure)) }
    finally { if (!signal.aborted) setPending('') }
  }
  const answer = feed.entries.filter(entry => entry.event_type === 'output.delta')
    .map(entry => entry.payload.text).filter(value => typeof value === 'string').join('')
  return <div aria-live="polite">
    <p className="muted">{feed.connection}</p>
    {answer && <pre className="instructions">{answer}</pre>}
    {error && <Banner tone="error">{error}</Banner>}
    {feed.entries.filter(entry => entry.event_type === 'approval.required').map(entry => {
      const id = entry.payload.approval_id
      const digest = entry.payload.invocation_binding_digest
      if (typeof id !== 'string' || typeof digest !== 'string') return null
      const status = feed.entries.find(event => event.event_type === 'approval.decided' && event.payload.approval_id === id)?.payload.status ?? decided[id]
      return <div key={entry.cursor}><strong>工具审批 · {String(entry.payload.tool_name)} · {String(entry.payload.risk_level)}</strong>
        {status ? <p>{String(status)}</p> : <div>
          <button type="button" disabled={!!pending} onClick={() => void decide(id, digest, 'approve')}>批准工具</button>
          <button type="button" disabled={!!pending} onClick={() => void decide(id, digest, 'reject')}>拒绝工具</button>
        </div>}
      </div>
    })}
    <ul>{feed.entries.filter(entry => entry.event_type !== 'output.delta' && entry.event_type !== 'run.started')
      .map(entry => <li key={entry.cursor}>{entry.event_type === 'retrieval.completed'
        ? `检索完成 · 引用数 ${entry.payload.citation_count}` : String(entry.payload.phase ?? entry.payload.tool_name ??
          entry.payload.safe_message ?? entry.payload.title ?? entry.event_type)}</li>)}</ul>
    {feed.connection === '暂时无法连接事件流' && <button onClick={feed.reconnect}>重新连接</button>}
  </div>
}

export function ChatPage({ api, space, user }: { api: WorkspaceApi; space: Space; user: string }) {
  const [items, setItems] = useState<SessionItem[]>([])
  const [selected, select] = useState(() => sessionStorage.getItem(`chat-selected:${user}:${space.id}`) ?? '')
  const [session, setSession] = useState<Session>()
  const [past, setPast] = useState<Turn[]>([])
  const [before, setBefore] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [cancelSent, setCancelSent] = useState('')
  const [observed, setObserved] = useState('')
  const [profiles, setProfiles] = useState<{ id: string; label: string }[]>([])
  const [profile, setProfile] = useState('default')
  const [attachments, setAttachments] = useState<Attachment[]>([])
  const [knowledge, setKnowledge] = useState(false)
  const scope = useRef<AbortController | null>(null)
  const channel = useRef<BroadcastChannel | null>(null)
  const dirtyAt = useRef(0)
  const pendingKey = useRef<{ signature: string; id: string } | undefined>(undefined)
  const draftKey = `chat-draft:${user}:${space.id}:${selected}`
  const base = 'chat-sessions'
  const path = `${base}/${selected}`
  const revoke = useCallback(() => { setSession(undefined); setPast([]); setError('当前身份已无法访问此会话。') }, [])

  const refresh = useCallback(async (signal: AbortSignal) => {
    if (!selected) return
    try {
      const state = await api.execution<Session>(space.id, path, signal)
      if (!signal.aborted) {
        setSession(previous => previous && previous.state_at > state.state_at ? previous : state)
        const saved = sessionStorage.getItem(`${draftKey}:submission`)
        const matched = saved && state.turns.find(turn => turn.run_id === saved && turn.status !== 'REJECTED')
        if (matched && sessionStorage.getItem(draftKey)?.trim() === matched.input) {
          sessionStorage.removeItem(draftKey)
          sessionStorage.removeItem(`${draftKey}:submission`)
          sessionStorage.removeItem(`${draftKey}:attachments`)
          pendingKey.current = undefined
          setAttachments([])
          setDraft(previous => previous.trim() === matched.input ? '' : previous)
        }
      }
    } catch (failure) {
      if (!signal.aborted) {
        if (failure instanceof ApiError && [401, 403, 404].includes(failure.status)) revoke()
        else setError(errorText(failure))
      }
    }
  }, [api, space.id, path, selected, revoke, draftKey])

  useEffect(() => {
    const controller = new AbortController()
    api.execution<SessionItem[]>(space.id, base, controller.signal).then(setItems, failure => {
      if (!controller.signal.aborted) setError(errorText(failure))
    })
    void api.execution<{ id: string; label: string }[]>(space.id, `${base}/model-profiles`, controller.signal)
      .then(setProfiles, failure => { if (!controller.signal.aborted) setError(errorText(failure)) })
    return () => controller.abort()
  }, [api, space.id])

  useEffect(() => {
    const controller = new AbortController()
    scope.current = controller
    setSession(undefined); setPast([]); setBefore(null); setError(''); setBusy(false); setCancelSent(''); setObserved('')
    const saved = sessionStorage.getItem(`${draftKey}:submission`)
    const text = sessionStorage.getItem(draftKey) ?? ''
    const attached = JSON.parse(sessionStorage.getItem(`${draftKey}:attachments`) ?? '[]') as Attachment[]
    setAttachments(attached)
    const savedKnowledge = sessionStorage.getItem(`${draftKey}:knowledge`) === '1'
    setKnowledge(savedKnowledge)
    pendingKey.current = saved && text.trim()
      ? { id: saved, signature: JSON.stringify([text.trim(), attached.map(item => item.id), savedKnowledge]) } : undefined
    dirtyAt.current = 0
    setDraft(selected ? text : '')
    if (selected) sessionStorage.setItem(`chat-selected:${user}:${space.id}`, selected)
    void refresh(controller.signal)
    const focus = () => void refresh(controller.signal)
    window.addEventListener('focus', focus)
    const bus = new BroadcastChannel(`workspace-chat:${user}:${space.id}`)
    bus.onmessage = event => { if (event.data === selected) focus() }
    channel.current = bus
    return () => { controller.abort(); bus.close(); window.removeEventListener('focus', focus) }
  }, [selected, draftKey, refresh, user, space.id])

  const current = session?.turns.at(-1)
  const unsettled = current?.status === 'PENDING' || current?.status === 'UNKNOWN'
  const deadline = session?.idle_deadline
  useEffect(() => {
    const signal = scope.current?.signal
    if (!signal || !session || session.status === 'SUSPENDED') return
    if (unsettled) {
      const timer = setInterval(() => void refresh(signal), 3500)
      return () => clearInterval(timer)
    }
    if (deadline) {
      const timer = setTimeout(() => void refresh(signal), Math.max(100, Date.parse(deadline) - Date.now() + 75))
      return () => clearTimeout(timer)
    }
  }, [deadline, session?.id, session?.status, unsettled, refresh])

  async function create() {
    const signal = scope.current?.signal
    if (!signal) return
    try {
      const row = await api.execution<SessionItem>(space.id, base, signal, 'POST',
        { session_id: crypto.randomUUID(), model_profile: profile })
      setItems(previous => [row, ...previous]); select(row.id)
    } catch (failure) { if (!signal.aborted) setError(errorText(failure)) }
  }

  async function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const input = draft.trim()
    const signal = scope.current?.signal
    if (!input || !signal || busy || session?.status !== 'ACTIVE' || unsettled) return
    const attachment_ids = attachments.map(item => item.id)
    const signature = JSON.stringify([input, attachment_ids, knowledge])
    const key = pendingKey.current?.signature === signature ? pendingKey.current : { signature, id: crypto.randomUUID() }
    pendingKey.current = key
    sessionStorage.setItem(`${draftKey}:submission`, key.id)
    setBusy(true); setError('')
    try {
      await api.execution(space.id, `${path}/turns`, signal, 'POST',
        { run_id: key.id, input, attachment_ids, use_knowledge: knowledge })
      if (signal.aborted) return
      setDraft(previous => previous.trim() === input ? '' : previous)
      if (sessionStorage.getItem(draftKey)?.trim() === input) sessionStorage.removeItem(draftKey)
      sessionStorage.removeItem(`${draftKey}:submission`); pendingKey.current = undefined
      sessionStorage.removeItem(`${draftKey}:attachments`); setAttachments([])
      channel.current?.postMessage(selected)
    } catch (failure) {
      if (!signal.aborted) setError(errorText(failure))
    } finally {
      if (!signal.aborted) { setBusy(false); void refresh(signal) }
    }
  }

  async function wake() {
    const signal = scope.current?.signal
    if (!signal || busy) return
    setBusy(true); setError('')
    try {
      const next = await api.execution<Session>(space.id, `${path}/wake`, signal, 'POST')
      if (!signal.aborted) {
        setSession(previous => previous && previous.state_at <= next.state_at
          ? { ...previous, status: next.status, idle_deadline: next.idle_deadline, state_at: next.state_at } : previous)
        channel.current?.postMessage(selected)
      }
    } catch (failure) { if (!signal.aborted) { setError(errorText(failure)); void refresh(signal) } }
    finally { if (!signal.aborted) setBusy(false) }
  }

  function edit(value: string) {
    if (pendingKey.current && pendingKey.current.signature !== JSON.stringify([value.trim(), attachments.map(item => item.id), knowledge])) {
      pendingKey.current = undefined
      sessionStorage.removeItem(`${draftKey}:submission`)
    }
    setDraft(value); sessionStorage.setItem(draftKey, value)
    const signal = scope.current?.signal
    if (!signal || !value.trim() || Date.now() - dirtyAt.current < 8_000) return
    dirtyAt.current = Date.now()
    void api.execution<Session>(space.id, `${path}/activity`, signal, 'POST').then(next => {
      if (!signal.aborted) setSession(previous => previous && previous.state_at <= next.state_at
        ? { ...previous, status: next.status, idle_deadline: next.idle_deadline, state_at: next.state_at } : previous)
    }, failure => {
      if (!signal.aborted && failure instanceof ApiError && [401, 403, 404].includes(failure.status)) revoke()
    })
  }

  async function addAttachment(file: File) {
    const signal = scope.current?.signal
    if (!signal || !session || busy || attachments.length >= 3) return
    setBusy(true)
    try {
      const uploaded = await api.uploadChatAttachment<Attachment>(space.id, path, file, signal)
      if (signal.aborted) return
      const next = [...attachments, uploaded]
      sessionStorage.setItem(`${draftKey}:attachments`, JSON.stringify(next))
      sessionStorage.removeItem(`${draftKey}:submission`); pendingKey.current = undefined
      setAttachments(next)
    } catch (failure) { if (!signal.aborted) setError(errorText(failure)) }
    finally { if (!signal.aborted) setBusy(false) }
  }

  async function removeAttachment(id: string) {
    const signal = scope.current?.signal
    if (!signal || busy) return
    setBusy(true)
    try {
      await api.execution(space.id, `${path}/attachments/${id}`, signal, 'DELETE')
      if (signal.aborted) return
      const next = attachments.filter(item => item.id !== id)
      sessionStorage.setItem(`${draftKey}:attachments`, JSON.stringify(next))
      sessionStorage.removeItem(`${draftKey}:submission`); pendingKey.current = undefined
      setAttachments(next)
    } catch (failure) { if (!signal.aborted) setError(errorText(failure)) }
    finally { if (!signal.aborted) setBusy(false) }
  }

  async function older() {
    const cursor = before ?? session?.next_before
    const signal = scope.current?.signal
    if (!cursor || !signal) return
    try {
      const page = await api.execution<Session>(space.id, `${path}?before=${cursor}`, signal)
      if (!signal.aborted) { setPast(previous => [...page.turns, ...previous]); setBefore(page.next_before ?? '') }
    } catch (failure) { if (!signal.aborted) setError(errorText(failure)) }
  }

  const load = () => { if (scope.current) void refresh(scope.current.signal) }
  return <>
    <header className="page-heading"><div><h1>普通聊天</h1><p>Native</p></div>
      <div><label>新会话模型 <select aria-label="新会话模型" value={profile} onChange={event => setProfile(event.target.value)}>
        {profiles.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
      </select></label><button className="button primary" onClick={() => void create()}>新建会话</button></div></header>
    {error && <Banner tone="error">{error}</Banner>}
    <div className="space-grid">
      <aside className="panel"><h2>会话</h2>{items.map(item =>
        <p key={item.id}><button className="button secondary" aria-pressed={item.id === selected}
          onClick={() => select(item.id)}>{item.title}</button></p>)}</aside>
      <section className="panel">
        <p className="muted">OpenCode 和 DeepSeek Harness 通过现有任务入口运行。普通聊天使用 Native 的持久多轮上下文。</p>
        {session ? <>
          <p className="muted">会话模型 · {profiles.find(item => item.id === session.model_profile)?.label ?? session.model_profile}</p>
          {session.status === 'SUSPENDED' && <Banner tone="notice">当前会话已挂起
            <button className="button primary" disabled={busy} onClick={() => void wake()}>继续会话</button></Banner>}
          {(before ?? session.next_before) && <button onClick={() => void older()}>读取更早消息</button>}
          {[...new Map([...past, ...session.turns].map(turn => [turn.run_id, turn])).values()].map(turn =>
            <article key={turn.run_id}><h3>你</h3><p className="instructions">{turn.input}</p>
              <h3>助手</h3>{turn.output ? <pre className="instructions">{turn.output}</pre> :
                <p className="muted">{statusLabels[turn.status] ?? turn.status} {turn.error_code}</p>}
              {turn.total_tokens !== undefined && <p className="muted">Provider 记录用量 · {turn.total_tokens} Token</p>}
              {!!turn.attachment_ids?.length && <p className="muted">已使用 {turn.attachment_ids.length} 个附件</p>}
              {!!turn.citations?.length && <div><h4>检索来源</h4>{turn.citations.map(citation =>
                <details key={citation.id}><summary>{citation.label || citation.document_id}{citation.page ? ` · 第 ${citation.page} 页` : ''}</summary>
                  <p>{citation.excerpt}</p><small>文档 {citation.document_id} · 片段 {citation.chunk_id}</small>
                </details>)}</div>}
              {turn.use_knowledge && turn.status !== 'PENDING' && !turn.citations?.length &&
                <p className="muted">本轮没有可查看的检索来源。</p>}
              {turn.run_id === current?.run_id && unsettled && <LiveTurn key={turn.run_id} api={api} runId={turn.run_id}
                onSettled={load} onRevoked={revoke} />}
              {turn.status !== 'PENDING' && turn.status !== 'REJECTED' && <button className="text-button"
                onClick={() => setObserved(observed === turn.run_id ? '' : turn.run_id)}>执行事件</button>}
              {observed === turn.run_id && <RunEvents key={turn.run_id} api={api} runId={turn.run_id}
                active={false} onRevoked={revoke} />}
            </article>)}
          {unsettled && cancelSent !== current?.run_id && <button className="button secondary" onClick={async () => {
            if (!current || !scope.current) return
            const signal = scope.current.signal
            try { await api.taskAction(`/runs/${current.run_id}/cancel`, signal); setCancelSent(current.run_id); load() }
            catch (failure) { if (!signal.aborted) setError(errorText(failure)) }
          }}>停止生成</button>}
          <form className="definition-form" onSubmit={send}>
            <label htmlFor="chat-input">消息</label>
            <textarea id="chat-input" rows={4} maxLength={4000} value={draft} onChange={event => edit(event.target.value)} />
            {session.knowledge_enabled && <label><input type="checkbox" checked={knowledge} onChange={event => {
              setKnowledge(event.target.checked)
              sessionStorage.setItem(`${draftKey}:knowledge`, event.target.checked ? '1' : '0')
              sessionStorage.removeItem(`${draftKey}:submission`); pendingKey.current = undefined
            }} />检索共享知识库</label>}
            <label>附件 <input aria-label="聊天附件" type="file" accept=".txt,.md,.csv,.json"
              disabled={busy || attachments.length >= 3 || session.status !== 'ACTIVE'}
              onChange={event => {const file = event.target.files?.[0]; event.target.value = ''; if (file) void addAttachment(file)}} /></label>
            {attachments.map(item => <p key={item.id}>{item.name} <button type="button" className="text-button"
              disabled={busy} onClick={() => void removeAttachment(item.id)}>移除</button></p>)}
            <button className="button primary" disabled={busy || session.status !== 'ACTIVE' || unsettled ||
              current?.status === 'UNKNOWN' || !draft.trim()}>发送</button>
          </form>
        </> : <p>选择或新建会话。</p>}
      </section>
    </div>
  </>
}
