import { useEffect, useEffectEvent, useRef, useState } from 'react'
import { ApiError, errorText, type WorkspaceApi } from './api'
import { Banner } from './spaces'
import { SseParser } from './sse'

type Entry = { cursor: number; event_type: string; payload: Record<string, unknown>; created_at?: string }
type History = { events: Entry[]; next_cursor: number; has_more: boolean }
const limit = 240
const eventNames: Record<string, string> = {
  'run.started': '执行已接纳', 'run.progress': '执行进展', 'output.delta': '输出片段',
  'run.completed': '执行结束', 'run.failed': '执行失败', 'run.error': '执行错误',
  'run.cancelled': '已取消', 'run.cancellation': '收到取消请求',
  'run.observation_lost': '观察中断', 'approval.required': '运行时请求审批',
}

const terminal = new Set(['run.completed', 'run.failed', 'run.cancelled', 'run.observation_lost'])

export function useRunFeed({ api, runId, active, onRevoked, onTerminal }: {
  api: WorkspaceApi; runId: string; active: boolean; onRevoked: () => void; onTerminal?: () => void
}) {
  const [entries, setEntries] = useState<Entry[]>([])
  const [connection, setConnection] = useState('正在读取事件历史…')
  const [truncated, setTruncated] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const revoked = useEffectEvent(onRevoked)
  const settled = useEffectEvent(() => onTerminal?.())
  useEffect(() => {
    const controller = new AbortController()
    let cursor = 0
    let retries = 0
    let reset = false
    let ended = false
    let timer: ReturnType<typeof setTimeout> | undefined
    const seen = new Map<number, Entry>()
    const add = (batch: Entry[]) => {
      for (const entry of batch) {
        if (entry.cursor <= cursor) continue
        seen.set(entry.cursor, entry)
        cursor = entry.cursor
        ended ||= terminal.has(entry.event_type)
        if (seen.size > limit) {
          seen.delete(seen.keys().next().value!)
          setTruncated(true)
        }
      }
      if (!controller.signal.aborted) setEntries([...seen.values()])
    }
    const deny = () => {
      setEntries([])
      setConnection('当前身份已无法读取事件。')
      revoked()
    }
    async function connect() {
      if (controller.signal.aborted) return
      try {
        // 每次连接先补历史，再从最后一个已收事件订阅。
        for (let i = 0; i < 5; i++) {
          const history = await api.observation<History>(
            `/runs/${encodeURIComponent(runId)}/events/history?after_cursor=${cursor}&limit=100`, controller.signal,
          )
          if (controller.signal.aborted) return
          add(history.events)
          if (!history.has_more) break
          if (i === 4) setTruncated(true)
        }
        if (ended || !active) {
          setConnection('已读取持久事件')
          if (ended && active) settled()
          return
        }
        const reader = (await api.eventStream(runId, cursor, controller.signal)).getReader()
        const parser = new SseParser()
        try {
          if (controller.signal.aborted) return
          setConnection('实时观察中')
          while (true) {
            const { value, done } = await reader.read()
            if (controller.signal.aborted) return
            const batch: Entry[] = []
            for (const { event, id: raw, data } of done ? parser.finish() : parser.feed(value)) {
              if (event === 'access.revoked') { deny(); return }
              const id = Number(raw)
              if (!event || !Number.isSafeInteger(id) || id <= cursor) continue
              batch.push({ cursor: id, event_type: event, payload: JSON.parse(data) })
            }
            if (batch.length) add(batch)
            if (ended) {
              setConnection('事件流已结束')
              settled()
              return
            }
            if (done) break
          }
        } finally {
          await reader.cancel().catch(() => undefined)
        }
      } catch (failure) {
        if (controller.signal.aborted) return
        if (failure instanceof ApiError && [401, 403, 404].includes(failure.status)) { deny(); return }
        if (failure instanceof ApiError && [410, 422].includes(failure.status) && cursor > 0 && !reset) {
          reset = true; cursor = 0; seen.clear(); setEntries([])
        }
      }
      if (controller.signal.aborted) return
      if (retries >= 3) {
        setConnection('暂时无法连接事件流')
      } else {
        setConnection('观察连接中断，正在重连…')
        timer = setTimeout(() => void connect(), 750 * 2 ** retries++ + Math.random() * 250)
      }
    }
    void connect()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [api, runId, active, attempt])
  return { entries, connection, truncated, reconnect: () => setAttempt(value => value + 1) }
}

export function RunApprovalControls({ api, runId, entries }: { api: WorkspaceApi; runId: string; entries: Entry[] }) {
  const [decided, setDecided] = useState<Record<string, string>>({})
  const [pending, setPending] = useState('')
  const [error, setError] = useState('')
  const scope = useRef<AbortController | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    scope.current = controller
    return () => controller.abort()
  }, [runId])
  async function decide(id: string, digest: string, action: 'approve' | 'reject') {
    const signal = scope.current?.signal
    if (!signal || pending) return
    setPending(id)
    setError('')
    try {
      const result = await api.toolApproval(runId, id, action, digest, signal)
      if (!signal.aborted) setDecided(previous => ({ ...previous, [id]: result.effective_status }))
    } catch (failure) { if (!signal.aborted) setError(errorText(failure)) }
    finally { if (!signal.aborted) setPending('') }
  }
  const requests = new Map(entries.filter(entry => entry.event_type === 'approval.required')
    .map(entry => [entry.payload.approval_id, entry]))
  return <>
    {error && <Banner tone="error">{error}</Banner>}
    {[...requests.values()].map(entry => {
      const id = entry.payload.approval_id
      const digest = entry.payload.invocation_binding_digest
      if (typeof id !== 'string' || typeof digest !== 'string') return null
      const status = entries.find(event => event.event_type === 'approval.decided' && event.payload.approval_id === id)?.payload.status ?? decided[id]
      return <div key={entry.cursor}><strong>工具审批 · {String(entry.payload.tool_name)} · {String(entry.payload.risk_level)}</strong>
        {status ? <p>{String(status)}</p> : <div>
          <button type="button" disabled={!!pending} onClick={() => void decide(id, digest, 'approve')}>批准工具</button>
          <button type="button" disabled={!!pending} onClick={() => void decide(id, digest, 'reject')}>拒绝工具</button>
        </div>}
      </div>
    })}
  </>
}

export function RunEvents(props: Parameters<typeof useRunFeed>[0] & { approvals?: boolean }) {
  const { entries, connection, truncated, reconnect } = useRunFeed(props)

  return <section className="panel event-panel">
    <header className="panel-heading"><h2>执行事件</h2><span className="muted" role="status">{connection}</span></header>
    {connection === '暂时无法连接事件流' && <button type="button" className="button secondary" onClick={reconnect}>重新连接</button>}
    {truncated && <p className="muted">事件较多，页面仅展示本次读取的最近片段。</p>}
    {props.approvals && <RunApprovalControls api={props.api} runId={props.runId} entries={entries} />}
    {entries.length === 0 && <p className="muted">暂无可读取事件。</p>}
    <ol className="event-list">{entries.map(entry => {
      const message = ['text', 'safe_message', 'error_code', 'reason', 'phase'].map(key => entry.payload[key]).find(value => typeof value === 'string')
      return <li key={entry.cursor}><span className="event-cursor">#{entry.cursor}</span>
        <div><strong>{eventNames[entry.event_type] ?? entry.event_type}</strong>
          {typeof message === 'string' && <p className="event-message">{message}</p>}</div>
        {entry.created_at && <time>{new Date(entry.created_at).toLocaleTimeString()}</time>}
      </li>
    })}</ol>
  </section>
}
