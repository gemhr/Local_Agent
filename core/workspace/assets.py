"""个人不可变版本、目标团队候选及审核。所有写入复用 Space 事务锁。"""
from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5
from typing import Literal

from pydantic import Field
from sqlalchemy import select, func

from core.persistence.models import WorkspaceAssetVersionRow as Version, WorkspacePublicationRow as Review
from core.runtime.execution_aggregate import canonical_payload_digest as digest
from core.workspace.contracts import WorkspaceInput, Name, Revision
from core.workspace.configuration import WorkspaceConfiguration, _check_revision
from core.workspace.service import WorkspaceService, WorkspaceError


class SkillInput(WorkspaceInput):
    name: Name
    description: Name
    body: str = Field(min_length=1, max_length=65536)
    references: dict[str, str] = Field(default_factory=dict, max_length=31)
    asset_id: UUID | None = None
    expected_revision: Revision | None = None


class AgentFreeze(WorkspaceInput):
    config_id: UUID
    expected_revision: Revision
    skills: list[UUID] = Field(default_factory=list, max_length=16)
    tools: list[tuple[str, str]] = Field(default_factory=list, max_length=32)
    target_space: UUID | None = None


class Submit(WorkspaceInput):
    request_id: UUID
    candidate: UUID


def require(condition):
    if not condition:
        raise WorkspaceError("ASSET_DENIED", 403, "资产、版本或授权不可用")


async def resolve(s, space, key, kind):
    row = await s.get(Version, key)
    require(row and row.space_id == space.id and row.tenant_id == space.tenant_id
            and row.kind == kind and row.digest == digest(row.snapshot))
    if space.kind == "TEAM":
        require(await s.scalar(select(Review.id).filter_by(space_id=space.id, published=key, state="PUBLISHED")))
    return row


async def append(s, space, user, kind, asset, snapshot, source=None, expected=None):
    number = await s.scalar(select(func.max(Version.number)).filter_by(
        space_id=space.id, asset_id=asset, kind=kind)) or 0
    if expected is not None:
        _check_revision(number, expected)
    version = Version(id=uuid4(), tenant_id=space.tenant_id, space_id=space.id,
        owner_user_id=user, kind=kind, asset_id=asset, number=number+1, source_id=source,
        snapshot=snapshot, digest=digest(snapshot))
    s.add(version)
    await s.flush()
    return version


def view(row):
    return dict(id=row.id, asset_id=row.asset_id, kind=row.kind, number=row.number,
                source_id=row.source_id, digest=row.digest, snapshot=row.snapshot)


async def dependencies(s, space, principal, skills, tools, mcp, *, selecting=True):
    refs = {}
    for key in skills:
        row = await resolve(s, space, key, "SKILL")
        if selecting and space.kind == "TEAM":
            from core.workspace.asset_routes import Route
            route = await s.get(Route, (space.id, row.asset_id))
            require(route and route.routing.get("stable") == str(row.id))
        name = row.snapshot["name"]
        require(name not in refs)
        refs[name] = dict(id=str(key), digest=row.digest, description=row.snapshot["description"],
                          files=row.snapshot["files"])
    registrations = {}
    for server, tool in tools:
        entry = mcp.asset_tool(principal, space, server, tool)
        require(entry["local"] not in registrations)
        registrations[entry["local"]] = entry
    return dict(skills=refs, tools=registrations, target=str(space.id))


async def validate(s, space, principal, version, config, mcp):
    data = version.snapshot
    config.application.workspace_text_agent(data["base_agent_id"], data["base_agent_version"])
    current = await dependencies(s, space, principal, [UUID(v["id"]) for v in data["skills"].values()],
                                 [(v["server"], v["name"]) for v in data["tools"].values()], mcp, selecting=False)
    require(all(data[k] == v for k, v in current.items()))


async def freeze(config, mcp, principal, space_id, body):
    async with config.database.transaction() as s:
        space = (await WorkspaceService.require_write_access_in_session(s, principal, space_id, manage=True)).space
        require(space.kind == "PERSONAL")
        if isinstance(body, SkillInput):
            from core.skills.catalog import package_snapshot
            require(bool(body.asset_id) == bool(body.expected_revision))
            row = await append(s, space, principal.user_id, "SKILL", body.asset_id or uuid4(),
                               package_snapshot(body), expected=body.expected_revision)
        else:
            agent = await WorkspaceConfiguration.agent_in_space(s, principal, space_id, body.config_id)
            _check_revision(agent.revision, body.expected_revision)
            require(not agent.personal_runtime and agent.base_agent_id == "core_router")
            config.application.workspace_text_agent(agent.base_agent_id, agent.base_agent_version)
            target = (await WorkspaceService.require_access_in_session(s, principal, body.target_space)).space if body.target_space else space
            deps = await dependencies(s, target, principal, body.skills, body.tools, mcp)
            row = await append(s, space, principal.user_id, "AGENT", agent.id, dict(
                name=agent.name, instructions=agent.instructions, revision=agent.revision, runtime="NATIVE",
                base_agent_id=agent.base_agent_id, base_agent_version=agent.base_agent_version, **deps))
        return view(row)


def event(principal, state):
    return dict(actor=str(principal.user_id), state=state, at=datetime.now(UTC).isoformat())


async def submit(config, mcp, principal, team, body, *, state):
    from core.workspace.release_evaluation import verified, check_receipt
    proof = await verified(state, principal, team, body.candidate)
    async with config.database.transaction() as s:
        space = (await WorkspaceService.require_write_access_in_session(s, principal, team)).space
        require(space.kind == "TEAM")
        source = await s.get(Version, body.candidate)
        require(source and source.owner_user_id == principal.user_id and not source.source_id
                and source.tenant_id == principal.tenant_id)
        previous = await s.scalar(select(Review).filter_by(applicant=principal.user_id, request_id=body.request_id))
        if previous:
            require(previous.space_id == team and previous.candidate == source.id)
            return previous.id
        await check_receipt(s, state, team, source.id, proof)
        require(not await s.scalar(select(Review.id).filter_by(space_id=team, candidate=source.id)
                                   .where(Review.state.in_(["PENDING_REVIEW", "PUBLISHED", "REVOKED"]))))
        if source.kind == "AGENT":
            await validate(s, space, principal, source, config, mcp)
        item = Review(id=uuid4(), tenant_id=principal.tenant_id, space_id=team, kind=source.kind,
            request_id=body.request_id, candidate=source.id, applicant=principal.user_id,
            state="PENDING_REVIEW", history=[dict(event(principal, "PENDING_REVIEW"), gate=proof["gate_id"])])
        s.add(item)
        return item.id


async def decide(config, mcp, principal, team, key, action: Literal["approve","reject"], *, state):
    from core.workspace.release_evaluation import verified, check_receipt
    require(action in ("approve", "reject"))
    if action == "approve":
        async with config.database.transaction() as s:
            await WorkspaceService.require_write_access_in_session(s, principal, team, manage=True)
            pending = await s.get(Review, key)
            require(pending and pending.space_id == team and pending.applicant != principal.user_id)
            if pending.state == "PUBLISHED" and pending.reviewer == principal.user_id:
                return dict(state=pending.state, published=pending.published)
        proof = await verified(state, principal, team, pending.candidate)
    async with config.database.transaction() as s:
        space = (await WorkspaceService.require_write_access_in_session(s, principal, team, manage=True)).space
        item = await s.get(Review, key, with_for_update=True)
        require(item and item.space_id == team and space.kind == "TEAM")
        if item.state == ("PUBLISHED" if action == "approve" else "REJECTED") and item.reviewer == principal.user_id:
            return dict(state=item.state, published=item.published)
        if item.state == "PENDING_REVIEW":
            require(principal.user_id != item.applicant)
            item.reviewer = principal.user_id
            item.state = "REJECTED"
            if action == "approve":
                await check_receipt(s, state, team, item.candidate, proof)
                require(item.history[0].get("gate") == proof["gate_id"])
                from core.persistence.models import SpaceMemberRow
                require(space.owner_user_id == item.applicant or await s.scalar(select(SpaceMemberRow.user_id).filter_by(space_id=team, user_id=item.applicant)))
                source = await s.get(Version, item.candidate)
                require(source.digest == digest(source.snapshot))
                if source.kind == "AGENT":
                    await validate(s, space, principal, source, config, mcp)
                asset = uuid5(team, f"{source.kind}/{source.space_id}/{source.asset_id}")
                version = await append(s, space, principal.user_id, source.kind, asset, source.snapshot, source.id)
                item.published, item.state = version.id, "PUBLISHED"
        else:
            require(False)
        item.history = [*item.history, event(principal, item.state)]
        return dict(state=item.state, published=item.published)


def step_pin(version, tools):
    data = version.snapshot
    ceiling = set(data["tools"])
    if data["skills"]:
        ceiling.update(("load_skill", "read_skill_resource"))
    allowed = ceiling if tools is None else set(tools)
    require(allowed <= ceiling and ("read_skill_resource" not in allowed or "load_skill" in allowed))
    return dict(id=str(version.id), digest=version.digest, allowed=sorted(allowed),
                base=data["base_agent_id"], runtime=data["runtime"], skills=data["skills"], tools=data["tools"])


async def bind_run(db, context, mcp):
    """恢复及新 Run 均从原 Workspace 提交记录定位版本，不从当前草稿推断。"""
    from core.persistence.models import SpaceMemberRow, SpaceRow, UserRow, WorkspaceAgentSubmissionRow

    async with db.session() as s:
        submission = await s.get(WorkspaceAgentSubmissionRow, context.run_id)
        workflow = getattr(context, "workflow_asset", False)
        if workflow or (not submission and getattr(context, "recovering_asset_candidate", False)):
            from core.persistence.models import WorkflowTaskEventRow, WorkflowRunRow
            event = await s.scalar(select(WorkflowTaskEventRow).filter_by(platform_run_id=context.run_id))
            if not workflow and not event:
                return
            require(event and event.kind == "RESERVED" and event.facts.get("asset"))
            workflow = context.workflow_asset = True
            submission = await s.get(WorkflowRunRow, event.task_id)
            pin = event.facts["asset"]
        else:
            if not submission or "asset" not in submission.configuration:
                return
            pin = submission.configuration["asset"]

    async def guard(tool=None):
        async with db.session() as s:
            if workflow:
                row = await s.get(WorkflowRunRow, submission.workflow_run_id)
                require(row.status == "RUNNING" and not row.cancel_requested
                        and row.checkpoint.get("pending") == event.facts
                        and row.deadline > datetime.now(UTC))
            space = await s.get(SpaceRow, submission.space_id)
            user = await s.get(UserRow, submission.owner_user_id)
            require(space and user and user.disabled_at is None and space.tenant_id == user.tenant_id
                    and (space.owner_user_id == user.id or await s.get(SpaceMemberRow, (space.id, user.id))))
            if not workflow and pin.get("release"):
                from core.workspace.release_evaluation import active_source, composition
                member = await s.get(SpaceMemberRow, (space.id, user.id))
                require(user.id == space.owner_user_id or member and member.role == "ADMIN")
                claim = pin["release"]
                grant, source = await active_source(s, space, UUID(claim["source"]))
                require(str(grant.project) == claim["project"] and len(grant.history) == claim["generation"]
                        and source.digest == claim["content"] and submission.configuration.get("evaluation"))
                host, data, resources = await composition(s, space, source, UUID(claim["host"]))
                require(str(host.id) == claim["host"] and host.digest == claim["host_digest"]
                        and digest([data["skills"], data["tools"]]) == claim["dependencies"])
                if tool:
                    require(tool in context.asset_tools)
                context.candidate_execution = True
                context.release_model = claim["model"]
                return data, resources
            version = await resolve(s, space, UUID(pin["id"]), "AGENT")
            require(version.digest == pin["digest"])
            data = version.snapshot
            require(data["target"] == str(space.id))
            if pin.get("trial") and not workflow:
                from core.workspace.release_evaluation import composition
                trial = await resolve(s, space, UUID(pin["trial"]), "SKILL")
                _, data, resources = await composition(s, space, trial, version.id)
                require(data["skills"] == pin["skills"] and (not tool or tool in context.asset_tools))
                return data, resources
            if workflow:
                node = next((n for n in row.checkpoint["graph"]["nodes"] if n["key"] == event.facts["step"]), None)
                require(node and row.checkpoint["cursor"] == node["key"]
                        and row.checkpoint["step_assets"][node["key"]] == pin == step_pin(version, node.get("tools")))
            resources = {}
            for name, ref in data["skills"].items():
                skill = await resolve(s, space, UUID(ref["id"]), "SKILL")
                require(skill.digest == ref["digest"])
                resources[name] = skill.snapshot["content"]
            from types import SimpleNamespace
            actor = SimpleNamespace(tenant_id=user.tenant_id, user_id=user.id)
            for ref in data["tools"].values():
                require(mcp.asset_tool(actor, space, ref["server"], ref["name"]) == ref)
            if tool:
                require(tool in context.asset_tools)
            return data, resources

    data, context.asset_resources = await guard()
    context.asset_guard = guard
    allowed = set(pin["allowed"]) if workflow else None
    context.asset_skills = data["skills"] if allowed is None or "load_skill" in allowed else {}
    context.asset_mcp = {k:v for k,v in data["tools"].items() if allowed is None or k in allowed}
    if workflow:
        context.asset_resources = {k:v for k,v in context.asset_resources.items() if k in context.asset_skills}
    context.asset_tools = set(context.asset_mcp)
    if data["skills"]:
        context.asset_tools.update(("load_skill", "read_skill_resource"))
    if workflow:
        context.asset_tools.intersection_update(allowed)
