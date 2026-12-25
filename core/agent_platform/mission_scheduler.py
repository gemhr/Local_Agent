"""短租约调度。数据库内推进，每批最多 16 项，事务外申请执行 Slot。"""
import asyncio
from datetime import timedelta
from itertools import cycle
import logging
from uuid import uuid4

from sqlalchemy import select, func, or_, case
from sqlalchemy.exc import SQLAlchemyError

from core.agent_platform import missions as ms, mission_execution as ex, mission_ci, task_loop
from core.persistence.errors import PersistenceError
from core.persistence.repositories.runtime import lock_run_scope
from core.workspace.service import WorkspaceError

log = logging.getLogger(__name__)
M = ms.Mission
C = ms.Cycle


class StaleClaim(Exception):
    pass


_small_batch_turn = cycle(range(3))


async def claim(db, owner, limit=16):
    async with db.transaction() as s:
        now = await s.scalar(select(func.clock_timestamp()))
        active = select(C.cycle_id).where(C.mission_id == M.mission_id, C.settlement_status == "RESERVED").exists()
        expired = (M.deadline_at <= now) & M.status.not_in(ms.TERMINAL)
        due = M.next_check_at <= now
        event = mission_ci.unmatched(M).correlate(M).exists()
        receipts = (M.status == "BLOCKED") & M.reason_code.in_(("MISSION_BUDGET", "CHECK_LIMIT"))
        business = receipts & (M.mission_kind == ms.KIND) & event | (M.status.in_(("READY", "WAITING")) &
                                       (due | (event & M.wait_spec["retry"].astext.is_(None))))
        eligible = expired | (active & due) | business
        group = case((expired, 0), (active, 1), else_=2)
        # 事件可能早于下次定时检查。按上次状态推进时间排队，避免长间隔任务一直排在新任务后。
        priority = case((expired, M.deadline_at), (active, M.next_check_at),
                        else_=func.least(M.next_check_at, M.updated_at))
        query = select(M).where(or_(M.lease_until.is_(None), M.lease_until <= now),
                                eligible).with_for_update(skip_locked=True)
        size = max(0, min(limit, 16))
        # 每类保留一份，余量按止损、对账、业务顺序借用。极小批次轮换首类。
        first = next(_small_batch_turn) if 0 < size < 3 else 0
        rows = []
        for offset in range(3):
            if len(rows) == size:
                break
            kind = (first + offset) % 3
            quota = max(1, size - len(rows) - (2 - offset))
            stmt = query.where(group == kind).order_by(priority, M.mission_id).limit(quota)
            rows.extend(await s.scalars(stmt))
        if len(rows) < size:
            stmt = query.where(M.mission_id.not_in([m.mission_id for m in rows]))
            rows.extend(await s.scalars(stmt.order_by(group, priority, M.mission_id).limit(size - len(rows))))
        claims = []
        for m in rows:
            m.lease_owner, m.lease_token = owner, uuid4()
            m.lease_until = now + timedelta(seconds=30)
            m.fence += 1
            claims.append((m.mission_id, m.lease_token, m.fence, m.control_epoch))
        return claims


async def locked(s, ticket):
    key, token, fence, epoch = ticket
    m = await s.get(M, key, with_for_update=True, populate_existing=True)
    now = await s.scalar(select(func.clock_timestamp()))
    if (not m or (m.lease_token, m.fence, m.control_epoch) != (token, fence, epoch)
            or not m.lease_until or m.lease_until <= now):
        raise StaleClaim()
    return m, now


def invalidate(s, m, reason, status="BLOCKED"):
    m.control_epoch += 1
    ms.transition(s, m, "CONTROL", status, reason)


async def evaluate(s, m, now):
    events = list(await s.scalars(mission_ci.unmatched(m).order_by(ms.Inbox.received_at).limit(32)))
    facts = await mission_ci.latest(s, m)
    changed = facts != m.facts
    for e in events:
        ms.transition(s, m, "CONSUMED", m.status, m.reason_code, source=e.event_pk,
                      source_kind=e.event_type, evidence=e.evidence_ref, merged=not changed)
    if events and not changed and m.status == "WAITING" and now < m.next_check_at:
        return
    timer = m.status == "WAITING" and now >= m.next_check_at
    m.facts = facts
    if facts.get("outcome") == "PASS":
        ms.transition(s, m, "VERIFIED", "COMPLETED", verification=facts["verification"])
        return
    if m.status == "BLOCKED":
        return
    if timer or changed or not m.wait_spec:
        charge = ["wakes"] + (["checks"] if timer else []) + (["no_progress"] if timer and not changed else [])
        if any(m.spent[k] >= m.limits[k] for k in charge):
            ms.transition(s, m, "BLOCKED", "BLOCKED", "CHECK_LIMIT")
            return
        m.spent = {k: n+int(k in charge) for k, n in m.spent.items()}
        if changed:
            m.spent["no_progress"] = 0
    if m.status == "WAITING":
        ms.transition(s, m, "WAKE", "READY")
    if facts:
        wake = "event/"+str(events[0].event_pk) if events else f"check/{m.spent['wakes']}"
        if await ex.reserve(s, m, facts, wake) or m.status == "BLOCKED":
            m.next_check_at = now
            return
    grant = await s.get(ms.Grant, (m.mission_id, 1))
    m.next_check_at = min(now+timedelta(seconds=m.definition_json["interval"]), m.deadline_at, grant.expires_at)
    m.wait_spec = dict(subject=m.subject_id, events=m.definition_json["triggers"])
    ms.transition(s, m, "WAIT", "WAITING", "AWAIT_RETEST" if facts else "AWAIT_FAILURE",
                  next_check=m.next_check_at.isoformat())


async def advance(db, service, ticket):
    # 只读预取原 Run，必要时先取 Run advisory lock。持父锁后再锁子任务并核对身份。
    async with db.session() as s:
        child = await s.scalar(select(ex.WorkflowRunRow).join(C, C.child_task_id == ex.WorkflowRunRow.workflow_run_id)
            .where(C.mission_id == ticket[0], C.settlement_status == "RESERVED"))
        pending = child.checkpoint.get("pending") if child else None
    start = None
    async with db.transaction() as s:
        if pending:
            await lock_run_scope(s, pending["run_id"])
        m, now = await locked(s, ticket)
        c = await ex.active(s, m)
        if m.status not in ms.TERMINAL and now >= m.deadline_at:
            invalidate(s, m, "DEADLINE", "EXPIRED")
        receipts = m.status == "BLOCKED" and m.reason_code in ("MISSION_BUDGET", "CHECK_LIMIT")
        if receipts or m.status in ("READY", "WAITING", "RUNNING"):
            try:
                await ms.authority(s, m)
            except WorkspaceError as err:
                invalidate(s, m, err.code)
                receipts = False
        if c:
            m.next_check_at = now + timedelta(seconds=3)
            valid = m.status == "RUNNING" and c.control_epoch == m.control_epoch
            task = await s.get(ex.WorkflowRunRow, c.child_task_id, with_for_update=True) if c.child_task_id else None
            if task and task.checkpoint.get("pending") != pending:
                ms.release(m)
                return
            if task and (task.status in ("SUCCEEDED","FAILED","CANCELLED","PAUSED")) and await ex.settle(s, m, c, task):
                m.next_check_at = now
            elif not valid or (task and now >= task.deadline):
                if task and task.status not in ("CANCELLING","CANCELLED","FAILED","SUCCEEDED"):
                    await task_loop.control_mission_child(s, task, now, stop=True)
                if not await ex.settle(s, m, c, task):
                    m.next_check_at = now + timedelta(seconds=30)
            elif not task:
                task = await ex.attach(s, service, m, c)
                start = task.workflow_run_id
            elif task.reason in ("UNKNOWN", "DEADLINE_UNKNOWN"):
                invalidate(s, m, "UNKNOWN")
            elif task.status == "PENDING" or (task.status == "PAUSED" and task.reason == "LOGIN_REQUIRED"):
                await task_loop.control_mission_child(s, task, now, stop=False)
                start = task.workflow_run_id
        elif receipts or m.status in ("READY", "WAITING"):
            from core.agent_platform import signal_ci
            if m.mission_kind == signal_ci.KIND:
                if not receipts:
                    try:
                        await signal_ci.advance(s, m, now, service)
                    except WorkspaceError as err:
                        invalidate(s, m, err.code)
            else:
                await evaluate(s, m, now)
        if await s.scalar(select(func.clock_timestamp())) >= m.lease_until:
            raise StaleClaim()
        ms.release(m)
    if start:
        async with db.session() as s:
            task = await s.get(ex.WorkflowRunRow, start)
            principal = await ex.guard_child(s, task)
        await service._start(start, principal, task_loop=True)


class MissionScheduler:
    def __init__(self, db, service):
        self.db, self.service = db, service
        self.owner = str(uuid4())
        self.stop = asyncio.Event()

    async def tick(self):
        tickets = await claim(self.db, self.owner)
        for ticket in tickets:
            try:
                if self.stop.is_set():
                    async with self.db.transaction() as s:
                        m, _ = await locked(s, ticket)
                        ms.release(m)
                else:
                    await advance(self.db, self.service, ticket)
            except StaleClaim:
                continue
            except Exception as error:
                log.warning("长期任务推进失败 %s %s", ticket[0], type(error).__name__)
                try:
                    async with self.db.transaction() as s:
                        m, now = await locked(s, ticket)
                        if m.spent["retries"] >= m.limits["retries"] and m.status not in ms.TERMINAL:
                            invalidate(s, m, "RETRY_LIMIT")
                        else:
                            n = min(m.limits["retries"], m.spent["retries"]+1)
                            m.spent = dict(m.spent, retries=n)
                            m.wait_spec = dict(m.wait_spec, retry=n)
                            ms.transition(s, m, "RETRY", m.status, m.reason_code)
                        m.next_check_at = now + timedelta(seconds=5*2**m.spent["retries"])
                        ms.release(m)
                except StaleClaim:
                    continue
        return len(tickets)

    async def run(self):
        while not self.stop.is_set():
            delay = 2
            try:
                await self.tick()
            except (PersistenceError, SQLAlchemyError):
                log.warning("长期任务扫描数据库不可用")
                delay = 5
            try:
                await asyncio.wait_for(self.stop.wait(), delay)
            except TimeoutError:
                pass
