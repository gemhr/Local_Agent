import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router'
import { errorText, type Space, type WorkspaceApi } from './api'

type Graph = {workflow_id:string; version:string; name:string}
type Summary = {mission_id:string; instance_id:string; goal:string; revision:number; next_check:string; deadline:string; status:string; reason?:string}
type Page = {items:Summary[]; more:boolean}
type Budget = Record<string,number>
type Detail = Summary & {
  grant:string; grant_until:string; settlement_pending:boolean; last_sequence:number
  limits:Budget; reserved:Budget; spent:Budget; facts:Record<string,string>; scope:Graph & {team?:string; instance_id?:string; job?:number; cluster?:string; build?:string; resource?:number; case?:string}
  cycles:{cycle_id:string; number:number; task?:string; settlement:string; result?:{artifacts?:{digest:string;kind:string}[]}}[]
  events:{sequence:number; at:string; status:string; kind:string; reason?:string; summary:object}[]
}
const date = (s:string) => new Date(s).toLocaleString()

export function Missions({api,space}:{api:WorkspaceApi;space:Space}) {
  const {id} = useParams()
  const navigate = useNavigate()
  const base = '/spaces/'+space.id
  const root = base+'/missions'
  const query = '?space='+space.id
  const [offset,setOffset] = useState(0)
  const [page,setPage] = useState<Page>()
  const [graphs,setGraphs] = useState<Graph[]>([])
  const [detail,setDetail] = useState<Detail>()
  const [error,setError] = useState('')
  const [busy,setBusy] = useState(false)
  const [reload,refresh] = useState(0)
  const pending = useRef<{key:string; body:object} | undefined>(undefined)
  useEffect(() => {
    const controller = new AbortController()
    const signal = controller.signal
    let timer:number, cursor = 0
    setDetail(undefined)
    async function sync() {
      try {
        if (!id) {
          const [list,versions] = await Promise.all([
            api.observation<Page>(root+'?offset='+offset,signal),
            api.observation<Graph[]>(base+'/workflow-graphs',signal)])
          if (!signal.aborted) {setPage(list); setGraphs(versions)}
        } else {
          const path = root+'/'+id
          if (!cursor || await api.missionEvents(path,cursor,signal)) {
            const next = await api.observation<Detail>(path,signal)
            if (!signal.aborted) {setDetail(next); cursor=next.last_sequence}
          }
        }
        if (!signal.aborted) setError('')
      } catch(e) {
        cursor=0
        if (!signal.aborted) {setDetail(undefined); setError(errorText(e))}
      } finally {
        if (id && !signal.aborted) timer=window.setTimeout(sync,2500)
      }
    }
    void sync()
    return () => { controller.abort(); clearTimeout(timer) }
  },[api,id,base,root,offset,reload])

  async function submit(data:FormData) {
    const graph = graphs.find(g=>g.version===data.get('version'))
    const signal=data.has("investigation")
    if (!signal && !graph) return
    const key = JSON.stringify([...data.entries()])
    if (key!==pending.current?.key) {
      const deadline = new Date(Date.now()+Number(data.get('hours'))*3600000).toISOString()
      pending.current={key,body:{...(signal ? {
        investigation:data.get('investigation'),resource:Number(data.get('resource')),case:data.get('case'),build:data.get('build')
      } : {instance_id:data.get('instance'),workflow_id:graph!.workflow_id,version:graph!.version}),
        deadline_at:deadline,grant_until:deadline,consent:data.has('consent'),request_id:crypto.randomUUID(),
        interval_seconds:Number(data.get('interval')),limits:{total_tokens:Number(data.get('tokens'))}}}
    }
    setBusy(true)
    try {
      const m=await api.missionPost<Summary>(root,pending.current.body)
      pending.current=undefined
      navigate('/missions/'+m.mission_id+query)
    } catch(e) { setError(errorText(e)) } finally { setBusy(false) }
  }

  async function control(action:string) {
    if (!detail) return
    setBusy(true)
    try {
      await api.taskAction(root+'/'+id+'/'+action,new AbortController().signal,{expected_revision:detail.revision})
      refresh(n=>n+1)
    } catch(e) { setError(errorText(e)) } finally { setBusy(false) }
  }

  if (space.kind!=='PERSONAL') return <p>仅限本人个人空间</p>
  const m=detail?.mission_id===id ? detail : undefined
  const ended=m && ['COMPLETED','EXPIRED','CANCELLED','FAILED'].includes(m.status)
  return <section className="panel task-panel">
    <h2>长期任务 · CI 故障追踪</h2>
    {error && <p role="alert">{error}</p>}
    {!id ? <>
      <p>跟踪 stale_case_input 的首次失败，人工确认修复后，只有同一故障、环境和用例的复测通过才能完成。</p>
      <form onSubmit={e=>{e.preventDefault(); void submit(new FormData(e.currentTarget))}}>
        <label>合成场景实例 ID<input name="instance" required /></label>
        <label>已发布诊断图<select required name="version"><option value="">选择版本</option>
          {graphs.map(g=><option key={g.version} value={g.version}>{g.name} · {g.version.slice(0,12)}</option>)}</select></label>
        <p>请在<Link to={'/tasks/new'+query}>创建任务</Link>发布两步 Native 固定图，关键词依次为 FAIL 和 CASE，无审批和回边。</p>
        <label>期限（小时）<input name="hours" type="number" min="1" max="2160" defaultValue="24" required /></label>
        <label>检查间隔（秒）<input name="interval" type="number" min="5" max="86400" defaultValue="300" required /></label>
        <label>总 Token 上限<input name="tokens" type="number" min="1" max="1130496" defaultValue="77824" required /></label>
        <label><input type="checkbox" required name="consent"/>授权在期限内无人值守读取该合成场景，最多 3 个子任务、6 次模型、6 次只读工具调用，不执行修复。</label>
        <button className="button primary" disabled={busy}>创建长期任务</button>
      </form>
      <details><summary>等待 TaskMesh 定向修复</summary>
        <form onSubmit={e=>{e.preventDefault(); void submit(new FormData(e.currentTarget))}}>
          <label>调查 Workflow ID<input name="investigation" required /></label>
          <label>原资源编号<input type="number" min="1" name="resource" required /></label>
          <label>失败用例路径<input name="case" required /></label>
          <label>目标修复 SHA-256<input name="build" pattern="[0-9a-f]{64}" required /></label>
          <label>等待小时<input type="number" name="hours" min="1" max="2160" defaultValue="48" required /></label>
          <input type="hidden" name="interval" value="900"/><input type="hidden" name="tokens" value="77824"/>
          <label><input type="checkbox" required name="consent"/>授权每 15 分钟只读核查原批次与修复发布。回归需要单独批准。</label>
          <button disabled={busy}>开始等待</button>
        </form>
      </details>
      <h3>我的长期任务</h3>
      {page?.items.map(x=><p key={x.mission_id}><Link to={'/missions/'+x.mission_id+query}>{x.instance_id}</Link> · {x.status} · {x.reason}</p>)}
      <button disabled={!offset} onClick={()=>setOffset(offset-20)}>上一页</button>
      <button disabled={!page?.more} onClick={()=>setOffset(offset+20)}>下一页</button>
    </> : <>
      <Link to={'/missions'+query}>返回列表</Link>
      {m && <>
        <h3>{m.status} · {m.reason}</h3>
        <p>{m.goal} · {m.instance_id}</p>
        {m.scope.team && <section>
          <h3>TaskMesh · Job {m.scope.job}</h3>
          <Link to={'/tasks/WORKFLOW/'+m.scope.instance_id+'?space='+m.scope.team}>原调查与诊断</Link>
          <p className="identifier">簇 {m.scope.cluster} · 资源 {m.scope.resource} · {m.scope.case}</p>
          <p className="identifier">等待修复摘要 {m.scope.build}</p>
          {m.reason==='PENDING_APPROVAL' && <button disabled={busy} onClick={async()=>{
            setBusy(true)
            try {
              const r=await api.missionPost<{run_id:string}>(root+'/'+id+'/regression',{expected_revision:m.revision})
              navigate('/tasks/AGENT/'+r.run_id+'?space='+m.scope.team)
            } catch(e){setError(errorText(e))} finally {setBusy(false)}
          }}>发起回归审批</button>}
          <p>{m.status==='COMPLETED'?'目标用例已通过，安全结算已核实。':'尚未确认修复。审批和受理不代表用例通过。'}</p>
        </section>}
        <p>授权 {m.grant} 至 {date(m.grant_until)} · 截止 {date(m.deadline)}</p>
        {m.status==='WAITING' && <p>下次检查 {date(m.next_check)}</p>}
        {m.settlement_pending && <p role="status">原操作尚未结算，未知状态保留预约。停止追踪不代表外部操作已结束。</p>}
        <p>撤销后不能在原任务重新授权。需要继续时请新建。</p>
        {!ended && <div className="form-actions">
          {m.status!=='BLOCKED' && <button disabled={busy} onClick={()=>void control(m.status==='PAUSED'?'resume':'pause')}>{m.status==='PAUSED'?'继续':'暂停'}</button>}
          <button disabled={busy} onClick={()=>void control('cancel')}>取消追踪</button>
          <button disabled={busy || m.grant!=='ACTIVE'} onClick={()=>void control('revoke')}>撤销授权</button>
        </div>}
        <h3>额度 · 消耗 / 预约 / 总量</h3>
        {Object.entries(m.limits).map(([k,n])=><div key={k}>{k} · {m.spent[k]} / {m.reserved[k]} / {n}</div>)}
        <h3>可信证据与诊断</h3>
        {Object.entries(m.facts).map(([k,v])=><div className="identifier" key={k}>{k} · {v}</div>)}
        {m.cycles.map(c=><div key={c.cycle_id}>轮次 {c.number} · {c.settlement} {c.task &&
          <Link to={'/tasks/WORKFLOW/'+c.task+query}>查看子任务及产物</Link>}
          {c.result?.artifacts?.map((a,i)=><p className="identifier" key={i}>{a.kind} · {a.digest}</p>)}</div>)}
        <h3>最近 50 条变更</h3>
        {m.events.map(e=><details key={e.sequence}><summary>#{e.sequence} {date(e.at)} · {e.kind} · {e.status} {e.reason}</summary>
          <p className="identifier">{JSON.stringify(e.summary)}</p></details>)}
      </>}
    </>}
  </section>
}
