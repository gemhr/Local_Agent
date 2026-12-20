"""Mission 只管理轮次、授权与结算。Checkpoint 的写入留在 Task 层。"""
from math import ceil
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from sqlalchemy import func, select

from core.agent_platform import missions as ms, task_loop
from core.persistence.models import WorkflowRunRow, WorkflowTaskEventRow
from core.persistence.repositories.workflow_checkpoints import TOKEN_KEYS
from core.runtime.execution_aggregate import canonical_payload_digest as digest
from core.workspace.contracts import PublishedGraphTask


async def active(s, m):
    return await s.scalar(select(ms.Cycle).where(ms.Cycle.mission_id == m.mission_id,
        ms.Cycle.settlement_status == "RESERVED"))


def request(m, cycle):
    scope = m.definition_json["scope"]
    fact = cycle.evidence_ref
    return PublishedGraphTask(kind="PUBLISHED_GRAPH", request_id=cycle.request_id,
        workflow_id=scope["workflow_id"], version=scope["version"],
        source=f"FAIL {fact['error']}\nCASE {scope['case']} {scope['environment']}")


async def guard_child(s, task, principal=None):
    cycle = await s.get(ms.Cycle, UUID(task.checkpoint["mission_cycle"]))
    if not cycle or cycle.child_task_id != task.workflow_run_id or cycle.settlement_status != "RESERVED":
        ms.deny("MISSION_CHILD_INVALID")
    m = await s.get(ms.Mission, cycle.mission_id)
    if (m.status != "RUNNING" or m.control_epoch != cycle.control_epoch or cycle.grant_version != 1
            or task.mode != "graph" or task.checkpoint["request"] != cycle.request_fingerprint
            or task.owner_user_id != m.owner_user_id or task.space_id != m.space_id
            or task.tenant_id != m.tenant_id or task.cancel_requested
            or task.status not in ("PENDING", "RUNNING", "PAUSED")
            or (principal and principal.token_id != "mission/"+str(m.mission_id))
            or await s.scalar(select(func.clock_timestamp())) >= task.deadline):
        ms.deny("MISSION_CONTROL_CHANGED")
    return await ms.authority(s, m)


def operation_guard(database, run_id):
    async def check():
        async with database.session() as s:
            task = await s.scalar(select(WorkflowRunRow).join(WorkflowTaskEventRow,
                WorkflowTaskEventRow.task_id == WorkflowRunRow.workflow_run_id).where(
                WorkflowTaskEventRow.platform_run_id == run_id, WorkflowTaskEventRow.kind == "RESERVED"))
            if (not task or task.status != "RUNNING"
                    or (task.checkpoint.get("pending") or {}).get("run_id") != run_id):
                ms.deny("MISSION_RUN_INVALID")
            await guard_child(s, task)
    return check


async def reserve(s, m, fact, wake):
    action = "diagnose/"+digest([fact["incident"], fact["digest"]])
    if await s.scalar(select(ms.Cycle.cycle_id).where(ms.Cycle.mission_id == m.mission_id,
                                                       ms.Cycle.action_key == action)):
        return None
    if await active(s, m):
        ms.deny("MISSION_BUSY", 409)
    available = {k: n-m.spent[k]-m.reserved[k] for k, n in m.limits.items()}
    task = m.definition_json["scope"]["task_limits"]
    allocation = dict(children=1, models=2, tools=2, active_seconds=min(180, available["active_seconds"]),
                      **{k: min(available[k], task[k]) for k in TOKEN_KEYS})
    if (any(n > available[k] for k, n in allocation.items()) or allocation["active_seconds"] < 2
            or allocation["input_tokens"] < 4096 or allocation["output_tokens"] < 4096
            or allocation["total_tokens"] < 8192):
        ms.transition(s, m, "BLOCKED", "BLOCKED", "MISSION_BUDGET")
        return None
    m.current_cycle_no += 1
    m.reserved = {k: n+allocation.get(k, 0) for k, n in m.reserved.items()}
    c = ms.Cycle(cycle_id=uuid4(), mission_id=m.mission_id, cycle_no=m.current_cycle_no, action_key=action,
        action_kind="DIAGNOSE", wake_key=wake, request_id=uuid5(NAMESPACE_URL, f"mission/{m.mission_id}/{action}"),
        intent_status="INTENT", child_kind="PUBLISHED_GRAPH", control_epoch=m.control_epoch, grant_version=1,
        budget_reservation=allocation, settlement_status="RESERVED", evidence_ref=fact)
    c.request_fingerprint = digest(request(m, c).model_dump(mode="json"))
    s.add(c)
    await s.flush()
    ms.transition(s, m, "RESERVED", "RUNNING", cycle=c.cycle_id, allocation=allocation, action=action)
    return c


async def attach(s, service, m, c):
    if (m.status != "RUNNING" or c.control_epoch != m.control_epoch or c.mission_id != m.mission_id
            or c.settlement_status != "RESERVED"):
        ms.deny("MISSION_STALE")
    principal = await ms.authority(s, m)
    task = await task_loop.create_task_in_transaction(s, service, principal, m.space_id, request(m, c),
                                                       cycle=c, deadline=min(m.deadline_at, principal.expires_at))
    if not c.child_task_id:
        c.child_task_id, c.intent_status = task.workflow_run_id, "ATTACHED"
        ms.transition(s, m, "ATTACHED", "RUNNING", cycle=c.cycle_id, task=c.child_task_id)
        await s.flush()
    elif c.child_task_id != task.workflow_run_id:
        ms.deny("MISSION_TASK_CONFLICT")
    return task


async def settle(s, m, c, task):
    if c.settlement_status != "RESERVED" or c.mission_id != m.mission_id:
        return False
    if c.child_task_id != (task.workflow_run_id if task else None):
        ms.deny("MISSION_TASK_CONFLICT")
    usage = dict.fromkeys(c.budget_reservation, 0)
    result = dict(status="UNSENT")
    if task:
        state = task.checkpoint
        if state["mission_cycle"] != str(c.cycle_id):
            ms.deny("MISSION_TASK_CONFLICT")
        if state.get("pending") or task.status not in ("SUCCEEDED", "FAILED", "CANCELLED", "PAUSED"):
            return False
        if task.status == "PAUSED" and task.reason in ("UNKNOWN", "DEADLINE_UNKNOWN", "LOGIN_REQUIRED"):
            return False
        usage["children"] = 1
        for k in (*TOKEN_KEYS, "models", "tools"):
            usage[k] = state["totals"][k] - state["remaining"][k]
        events = list(await s.scalars(select(WorkflowTaskEventRow).where(
            WorkflowTaskEventRow.task_id == task.workflow_run_id,
            WorkflowTaskEventRow.kind.in_(("RESERVED", "SETTLED"))
        ).order_by(WorkflowTaskEventRow.sequence)))
        starts = {e.facts["intent"]: e.created_at for e in events if e.kind == "RESERVED"}
        visits = [e.facts for e in events if e.kind == "SETTLED"]
        # 按访问持有包络的墙钟时间向上取整，包含恢复延迟，不计等待业务事件或排队时间。
        seconds = sum(max(0, (e.created_at-starts[e.facts["intent"]]).total_seconds())
                      for e in events if e.kind == "SETTLED" and e.facts["token_source"] != "UNSENT")
        usage["active_seconds"] = min(ceil(seconds), c.budget_reservation["active_seconds"])
        result = dict(status=task.status, reason=task.reason, task=task.workflow_run_id, visits=visits,
                      artifacts=[r for v in visits for r in v["evidence_refs"]])
    m.reserved = {k: n-c.budget_reservation.get(k, 0) for k, n in m.reserved.items()}
    m.spent = {k: n+usage.get(k, 0) for k, n in m.spent.items()}
    c.intent_status, c.settlement_status = result["status"], "SETTLED"
    c.settled_at, c.result_ref = func.clock_timestamp(), dict(result, usage=usage)
    status, reason = m.status, m.reason_code
    if status == "RUNNING":
        status, reason = ("READY", None) if result["status"] == "SUCCEEDED" else ("BLOCKED", "CHILD_INCOMPLETE")
    ms.transition(s, m, "SETTLED", status, reason, cycle=c.cycle_id, usage=usage)
    return True
