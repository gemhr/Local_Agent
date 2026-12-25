"""个人空间 CI 持续追踪。只有受控模板可获得限时委托。"""
from datetime import datetime, timedelta, UTC
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from core.auth import ObjectAuthorizationService as Auth, Principal, AuthError
from core.ci_simulation.models import ScenarioInstanceRow
from core.persistence.models import (
    WorkspaceMissionRow as Mission, WorkspaceMissionGrantRow as Grant,
    WorkspaceMissionCycleRow as Cycle, WorkspaceMissionEventRow as Event,
    MissionBusinessEventRow as Inbox, WorkflowVersionRow, WorkspaceAgentRow, SpaceRow, UserRow,
)
from core.persistence.repositories.runtime import lock_run_scope
from core.runtime.execution_aggregate import canonical_payload_digest as digest
from core.workspace.contracts import GraphPublication
from core.workspace.service import WorkspaceError

TERMINAL = {"COMPLETED", "CANCELLED", "EXPIRED", "FAILED"}
KIND = "CI_FAILURE_FOLLOWUP"


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    children: int = Field(3, ge=1, le=20)
    models: int = Field(6, ge=1, le=40)
    tools: int = Field(6, ge=1, le=40)
    active_seconds: int = Field(540, ge=2, le=3600)
    input_tokens: int = Field(65536, ge=1, le=1048576)
    output_tokens: int = Field(12288, ge=1, le=81920)
    total_tokens: int = Field(77824, ge=1, le=1130496)
    checks: int = Field(288, ge=1, le=10000)
    wakes: int = Field(320, ge=1, le=11000)
    retries: int = Field(3, ge=0, le=3)
    no_progress: int = Field(288, ge=1, le=10000)


class SignalWait(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    investigation: UUID
    resource: int = Field(gt=0, strict=True)
    case: str = Field(pattern=r"^(rx|tx)/(gain|offset)/[0-9]{1,2}$")
    build: str = Field(pattern="^[a-f0-9]{64}$")
    deadline_at: datetime
    grant_until: datetime
    interval_seconds: int = Field(300, ge=5, le=86400, strict=True)
    limits: Limits = Field(default_factory=Limits)
    consent: bool = Field(strict=True)


class CreateMission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    instance_id: UUID
    workflow_id: UUID
    version: str = Field(pattern="^[a-f0-9]{64}$")
    deadline_at: datetime
    grant_until: datetime
    interval_seconds: int = Field(300, ge=5, le=86400, strict=True)
    limits: Limits = Field(default_factory=Limits)
    consent: bool = Field(strict=True)


def deny(reason="MISSION_DENIED", code=403):
    raise WorkspaceError(reason, code, "长期任务不可用或授权条件不满足")


async def owner_space(s, principal, space):
    await Auth.require_current_human_in_session(s, principal)
    row = await s.get(SpaceRow, space)
    if not row or (row.kind, row.owner_user_id, row.tenant_id) != ("PERSONAL", principal.user_id, principal.tenant_id):
        deny()


async def assets(s, principal, space, instance_id, workflow_id, version):
    instance = await s.get(ScenarioInstanceRow, instance_id)
    release = await s.get(WorkflowVersionRow, ("graph:"+workflow_id, version))
    snap = release.definition_snapshot if release else None
    if (not instance or instance.scenario_key != "stale_case_input" or instance.owner_user_id != principal.user_id
            or instance.tenant_id != principal.tenant_id or not snap or digest(snap) != version
            or snap["space_id"] != str(space) or snap["tenant_id"] != principal.tenant_id
            or snap["mode"] != "graph" or not snap["lookup"]):
        deny("MISSION_ASSET_DENIED")
    graph = GraphPublication.model_validate(snap["graph_release"])
    nodes = graph.graph.nodes
    if (any(n.tools is not None for n in nodes) or str(graph.workflow_id) != workflow_id or [t.contains for t in graph.targets] != ["FAIL", "CASE"]
            or [n.agent for n in nodes] != ["a1", "a2"] or graph.graph.visits != 2
            or any(n.approval or n.cases for n in nodes)
            or [n.default.target for n in nodes] != [nodes[1].key, "SUCCESS"]):
        deny("MISSION_GRAPH_DENIED")
    configs = []
    for target in graph.targets:
        if target.version_id:
            raise WorkspaceError("MISSION_AGENT_DENIED", 409, "长期任务不接纳资产版本")
        agent = await s.get(WorkspaceAgentRow, target.config_id)
        if (not agent or agent.personal_runtime is not None or agent.space_id != space
                or agent.tenant_id != principal.tenant_id or agent.revision != target.revision
                or agent.base_agent_id != "core_router" or agent.base_agent_version != snap["agent_version"]):
            deny("MISSION_AGENT_DENIED")
        configs.append(digest([str(agent.id), agent.revision, agent.instructions, agent.name]))
    state = instance.current_state
    return dict(instance_id=instance_id, case=state["test_case"]["case_id"], environment=state["environment"]["environment_id"],
                template=instance.template_version, workflow_id=workflow_id, version=version, configs=configs,
                agent_version=snap["agent_version"], runtime="NATIVE", tools=["task_evidence_line"],
                operations=["READ_CI", "VERIFY_LINES"], skill="ci_evidence.v1", task_limits=graph.limits.model_dump())


def transition(s, m, kind, status, reason=None, *, cycle=None, source=None, actor=None, **summary):
    if m.status in TERMINAL and status != m.status:
        deny("MISSION_TERMINAL", 409)
    old = m.status
    m.revision += 1
    m.status, m.reason_code, m.updated_at = status, reason, func.clock_timestamp()
    if status in TERMINAL and old not in TERMINAL:
        m.completed_at = func.clock_timestamp()
    s.add(Event(mission_id=m.mission_id, sequence=m.revision, transition_id=f"{kind}/{m.revision}",
                event_kind=kind, source_event_pk=source, cycle_id=cycle, from_status=old, to_status=status,
                reason_code=reason, actor_kind="USER" if actor else "SYSTEM", actor_ref=str(actor or "scheduler"),
                safe_summary=summary))


def release(m):
    m.lease_owner = m.lease_token = m.lease_until = None


async def create(s, principal, space, body):
    await owner_space(s, principal, space)
    fingerprint = digest([str(space), body.model_dump(mode="json")])
    await lock_run_scope(s, f"mission/{principal.user_id}/{body.request_id}")
    old = await s.scalar(select(Mission).where(Mission.tenant_id == principal.tenant_id,
        Mission.creator_user_id == principal.user_id, Mission.request_id == body.request_id))
    if old:
        if old.request_fingerprint != fingerprint:
            deny("MISSION_CONFLICT", 409)
        return old
    now = await s.scalar(select(func.clock_timestamp()))
    if ("USER" not in principal.roles or not body.consent or not body.grant_until.tzinfo or not body.deadline_at.tzinfo
            or not now < body.grant_until <= body.deadline_at <= now+timedelta(days=90)):
        deny("MISSION_CONSENT_OR_TIME", 422)
    from core.agent_platform import signal_ci
    signal = isinstance(body, SignalWait)
    scope = (await signal_ci.scope_for(s, principal, body) if signal else
             await assets(s, principal, space, str(body.instance_id), str(body.workflow_id), body.version))
    limits = body.limits.model_dump()
    definition = dict(version=1, kind=KIND, scope=scope, goal="跟踪首次 CI 失败，人工修复后同环境同用例复测通过",
                      end="CONFIRMED_RETEST_PASS", triggers=["EXECUTION", "ACTION", "VERIFICATION"],
                      interval=body.interval_seconds, limits=limits, deadline=body.deadline_at.astimezone(UTC).isoformat())
    if signal:
        await lock_run_scope(s, "signal-mission/"+digest(scope))
        if await s.scalar(select(Mission.mission_id).where(
                Mission.owner_user_id == principal.user_id, Mission.mission_kind == signal_ci.KIND,
                Mission.definition_json["scope"] == scope, Mission.status.not_in(TERMINAL))):
            deny("CI_MISSION_EXISTS", 409)
        definition.update(kind=signal_ci.KIND, goal="等待信号修复输入，人工审批后核对指定用例",
                          end="VERIFIED_SIGNAL", triggers=["RELEASE_HINT"])
    key = uuid4()
    m = Mission(mission_id=key, tenant_id=principal.tenant_id, space_id=space, creator_user_id=principal.user_id,
        owner_user_id=principal.user_id, request_id=body.request_id, request_fingerprint=fingerprint,
        definition_json=definition, definition_digest=digest(definition), definition_version=1, mission_kind=definition["kind"],
        subject_type=signal_ci.KIND if signal else "CI_INSTANCE", subject_id=str(key) if signal else str(body.instance_id), status="READY", revision=0, current_cycle_no=0,
        control_epoch=1, fence=0, next_check_at=now, deadline_at=body.deadline_at, wait_spec={}, facts={},
        limits=limits, reserved=dict.fromkeys(limits, 0), spent=dict.fromkeys(limits, 0))
    s.add(m)
    await s.flush()
    await Auth.bind_new_in_transaction(s, principal, "WORKSPACE_MISSION", str(key), space_id=space)
    s.add(Grant(mission_id=key, version=1, tenant_id=m.tenant_id, owner_user_id=m.owner_user_id,
                space_id=space, definition_digest=m.definition_digest, scope=scope,
                valid_from=now, expires_at=body.grant_until))
    transition(s, m, "CREATED", "READY", actor=principal.user_id, definition_digest=m.definition_digest)
    await s.flush()
    return m


async def authority(s, m):
    """内部短时 USER 投影只传给当前轮次，子任务与每次接纳仍须核对持久绑定。"""
    now = await s.scalar(select(func.clock_timestamp()))
    g = await s.get(Grant, (m.mission_id, 1))
    user = await s.get(UserRow, m.owner_user_id)
    d = m.definition_json
    if m.definition_version != 1 or d.get("version") != 1:
        deny("UNKNOWN_DEFINITION")
    from core.agent_platform import signal_ci
    signal = m.mission_kind == signal_ci.KIND
    if (digest(d) != m.definition_digest or m.mission_kind != d["kind"] or d["limits"] != m.limits
            or (not signal and m.mission_kind != KIND)
            or m.subject_id != (str(m.mission_id) if signal else d["scope"]["instance_id"]) or m.deadline_at.astimezone(UTC).isoformat() != d["deadline"]
            or not user or not g or g.revoked_at or not g.valid_from <= now < min(g.expires_at, m.deadline_at)
            or (g.tenant_id, g.space_id, g.owner_user_id, g.definition_digest, g.scope) != (
                m.tenant_id, m.space_id, m.owner_user_id, m.definition_digest, d["scope"])):
        deny("GRANT_INVALID")
    p = Principal(user.id, user.subject, frozenset({"USER"}), "mission/"+str(m.mission_id), now,
                  min(g.expires_at, m.deadline_at, now+timedelta(minutes=5)), tenant_id=m.tenant_id)
    try:
        await owner_space(s, p, m.space_id)
    except AuthError:
        deny("OWNER_REVOKED")
    if signal:
        await signal_ci.source(s, p, g.scope["instance_id"])
        return p
    if await assets(s, p, m.space_id, m.subject_id, g.scope["workflow_id"], g.scope["version"]) != g.scope:
        deny("MISSION_DRIFT")
    return p


async def owned(s, principal, space, key, lock=False):
    await owner_space(s, principal, space)
    m = await s.get(Mission, key, with_for_update=lock)
    if not m or (m.owner_user_id, m.tenant_id, m.space_id) != (principal.user_id, principal.tenant_id, space):
        deny("MISSION_NOT_FOUND", 404)
    return m


async def manage(s, principal, space, key, action, expected):
    m = await owned(s, principal, space, key, True)
    now = await s.scalar(select(func.clock_timestamp()))
    if m.revision != expected or m.status in TERMINAL or now >= m.deadline_at:
        deny("MISSION_STALE", 409)
    if action == "resume" and m.status == "PAUSED":
        await authority(s, m)
        status, reason = "READY", None
    elif action == "pause" and m.status in {"READY","RUNNING","WAITING"}:
        status, reason = "PAUSED", "USER_PAUSED"
    elif action == "cancel":
        status, reason = "CANCELLED", "USER_CANCELLED"
    elif action == "revoke":
        grant = await s.get(Grant, (key, 1))
        if grant.revoked_at:
            deny("ALREADY_REVOKED", 409)
        grant.revoked_at = now
        status, reason = "BLOCKED", "REVOKED"
    else:
        deny("MISSION_TRANSITION", 409)
    release(m)
    m.next_check_at = now
    m.control_epoch += 1
    transition(s, m, action.upper(), status, reason, actor=principal.user_id)
    return m
