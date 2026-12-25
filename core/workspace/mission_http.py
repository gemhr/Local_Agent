"""个人空间长期任务的访问与短连接增量同步。"""
import json
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, func

from core.agent_platform import missions as ms
from core.workspace.http import Actor

router = APIRouter(prefix="/spaces/{space_id}/missions", tags=["workspace missions"])


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1, strict=True)


def summary(m):
    return dict(mission_id=m.mission_id, status=m.status, reason=m.reason_code, revision=m.revision,
                instance_id=m.subject_id, deadline=m.deadline_at, next_check=m.next_check_at,
                created=m.created_at, goal=m.definition_json["goal"])


@router.post("", status_code=201)
async def create(request: Request, principal: Actor, space_id: UUID, body: ms.CreateMission | ms.SignalWait):
    worker = getattr(request.app.state, "mission_worker", None)
    if not worker or worker.done():
        ms.deny("MISSION_DISABLED", 503)
    async with request.app.state.workspace_service.database.transaction() as s:
        return summary(await ms.create(s, principal, space_id, body))


@router.get("")
async def page(request: Request, principal: Actor, space_id: UUID, offset: int = Query(0, ge=0),
               limit: int = Query(20, ge=1, le=50)):
    async with request.app.state.workspace_service.database.session() as s:
        await ms.owner_space(s, principal, space_id)
        rows = await s.scalars(select(ms.Mission).filter_by(tenant_id=principal.tenant_id, space_id=space_id,
            owner_user_id=principal.user_id).order_by(ms.Mission.created_at.desc(), ms.Mission.mission_id)
            .offset(offset).limit(limit+1))
        items = [summary(m) for m in rows]
        return dict(items=items[:limit], more=len(items)>limit)


async def cycles(s, key):
    return [dict(cycle_id=c.cycle_id, number=c.cycle_no, action=c.action_key, task=c.child_task_id,
                 settlement=c.settlement_status, result=c.result_ref, evidence=c.evidence_ref)
            for c in await s.scalars(select(ms.Cycle).filter_by(mission_id=key).order_by(ms.Cycle.cycle_no))]


async def history(s, m, after):
    if after > m.revision:
        ms.deny("MISSION_CURSOR", 409)
    rows = await s.scalars(select(ms.Event).where(ms.Event.mission_id == m.mission_id,
        ms.Event.sequence > after, ms.Event.sequence <= m.revision).order_by(ms.Event.sequence).limit(100))
    return [dict(sequence=e.sequence, kind=e.event_kind, status=e.to_status, reason=e.reason_code,
                 at=e.created_at, source=e.source_event_pk, cycle=e.cycle_id, summary=e.safe_summary) for e in rows]


@router.get("/{key}")
async def detail(request: Request, principal: Actor, space_id: UUID, key: UUID):
    async with request.app.state.workspace_service.database.transaction() as s:
        m = await ms.owned(s, principal, space_id, key, True)
        g = await s.get(ms.Grant, (key, 1))
        items = await cycles(s, key)
        now = await s.scalar(select(func.clock_timestamp()))
        return dict(**summary(m), limits=m.limits, reserved=m.reserved, spent=m.spent,
                    scope=g.scope, grant_until=g.expires_at, facts=m.facts,
                    grant="REVOKED" if g.revoked_at else "EXPIRED" if now >= g.expires_at else "ACTIVE",
                    settlement_pending=any(c["settlement"] == "RESERVED" for c in items), cycles=items,
                    events=await history(s, m, max(0, m.revision-50)), last_sequence=m.revision)


@router.get("/{key}/{view}")
async def records(request: Request, principal: Actor, space_id: UUID, key: UUID,
                  view: Literal["cycles","events","stream"], after: int = Query(0, ge=0)):
    async with request.app.state.workspace_service.database.session() as s:
        m = await ms.owned(s, principal, space_id, key)
        if view == "cycles":
            return await cycles(s, key)
        events = await history(s, m, after)
        if view == "events":
            return events
        frames = [f"id: {e['sequence']}\ndata: {json.dumps(jsonable_encoder(e))}\n\n" for e in events]
        return Response("".join(frames), media_type="text/event-stream", headers={"Cache-Control":"no-store"})


class ReleaseHint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: UUID
    build: str = Field(pattern="^[0-9a-f]{64}$")


@router.post("/{key}/release-hint")
async def hint(request: Request, principal: Actor, space_id: UUID, key: UUID, body: ReleaseHint):
    from core.agent_platform import signal_ci
    async with request.app.state.workspace_service.database.transaction() as s:
        m = await ms.owned(s, principal, space_id, key, True)
        await ms.authority(s, m)
        return await signal_ci.hint(s, m, body)


@router.post("/{key}/regression")
async def propose(request: Request, principal: Actor, space_id: UUID, key: UUID, body: Control):
    from core.agent_platform import signal_ci
    from core.workspace.contracts import AgentTask
    async with request.app.state.workspace_service.database.transaction() as s:
        m = await ms.owned(s, principal, space_id, key, True)
        if m.mission_kind != signal_ci.KIND or m.status != "WAITING" or m.reason_code != "PENDING_APPROVAL":
            ms.deny("CI_INTENT_UNAVAILABLE", 409)
        await ms.authority(s, m)
        scope = m.definition_json["scope"]
        cycle = await s.scalar(select(ms.Cycle).filter_by(mission_id=key, cycle_no=1))
        config = request.app.state.workspace_mcp.configs.get(scope["server"])
        if not config or not await signal_ci.released(s, principal, scope, config):
            ms.deny("CI_RELEASE_UNAVAILABLE")
        tool = config.tool_mapping_for("submit_job")
        if not tool or body.expected_revision != m.revision:
            ms.deny("MISSION_STALE", 409)
        task = AgentTask(kind="AGENT", request_id=cycle.request_id, regression=key,
            runtime_kind="NATIVE", agent_id="core_router", agent_version="builtin-1",
            input=f"仅申请一次 {tool.local_name} 定向回归，等待人工批准。参数为 "
                  + json.dumps(signal_ci.arguments(scope)) + "。返回受理信息，不判定修复。")
    return await request.app.state.workspace_tasks.launch_agent(principal, UUID(scope["team"]), task)


@router.post("/{key}/{action}")
async def manage(request: Request, principal: Actor, space_id: UUID, key: UUID,
                 action: Literal["pause","resume","cancel","revoke"], body: Control):
    async with request.app.state.workspace_service.database.transaction() as s:
        m = await ms.manage(s, principal, space_id, key, action, body.expected_revision)
        await s.flush()
        return summary(m)
