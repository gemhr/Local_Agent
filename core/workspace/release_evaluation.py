"""个人授权与发布评测。远端调用在空间事务之外，写回时重读资格和稳定基线。"""
import hmac
from uuid import UUID, uuid5

from sqlalchemy import select

from core.persistence.models import (SpaceMemberRow, SpaceRow, UserRow, WorkspaceCandidateRow as Candidate,
                                     WorkspaceReleaseRow as Route)
from core.workspace.assets import Version, Review, digest, event, require, resolve, validate
from core.workspace.service import WorkspaceService, WorkspaceError


def binding_for(state, tenant, team):
    client = getattr(state, "evaluation_client", None)
    binding = client and client.bindings.get((tenant, team))
    if not binding:
        raise WorkspaceError("EVALUATION_UNAVAILABLE", 503, "当前无法核验团队评测项目")
    return binding


async def grant(state, principal, team, key, enabled):
    async with state.workspace_service.database.transaction() as s:
        space = (await WorkspaceService.require_write_access_in_session(s, principal, team)).space
        source = await s.get(Version, key)
        require(space.kind == "TEAM" and source and source.tenant_id == space.tenant_id and not source.source_id
                and source.owner_user_id == principal.user_id and source.digest == digest(source.snapshot))
        require((await WorkspaceService.require_access_in_session(s, principal, source.space_id)).space.kind == "PERSONAL")
        row = await s.get(Candidate, (team, key))
        if enabled:
            binding = binding_for(state, space.tenant_id, team)
            if source.kind == "AGENT":
                await validate(s, space, principal, source, state.workspace_configuration, state.workspace_mcp)
                require(not source.snapshot["tools"])
            if not row:
                row = Candidate(space_id=team, candidate=key, project=binding.project, active=False,
                                asset_id=uuid5(team, f"{source.kind}/{source.space_id}/{source.asset_id}"),
                                evaluation={}, history=[])
                s.add(row)
            require(row.project == binding.project)
        require(row)
        if row.active != enabled:
            row.active = enabled
            row.history = [*row.history, event(principal, "GRANTED" if enabled else "WITHDRAWN")]
            row.evaluation = {}
        return dict(candidate=key, logical=row.asset_id, active=row.active)


async def composition(s, space, source, host_id=None):
    """从受权版本构造唯一执行组合，禁止引入外部工具或替换同名无关 Skill。"""
    host = source if source.kind == "AGENT" else await resolve(s, space, host_id, "AGENT")
    data = dict(host.snapshot)
    require(data["target"] == str(space.id) and data["base_agent_id"] == "core_router"
            and not data["tools"] and digest(host.snapshot) == host.digest)
    skills = dict(data["skills"])
    resources = {}
    for name, ref in skills.items():
        child = await resolve(s, space, UUID(ref["id"]), "SKILL")
        require(child.digest == ref["digest"])
        resources[name] = child.snapshot["content"]
    if source.kind == "SKILL":
        name = source.snapshot["name"]
        logical = source.asset_id if source.source_id else uuid5(space.id, f"SKILL/{source.space_id}/{source.asset_id}")
        for slot, ref in skills.items():
            child = await s.get(Version, UUID(ref["id"]))
            require((slot == name) == (child.asset_id == logical))
        skills[name] = dict(id=str(source.id), digest=source.digest, files=source.snapshot["files"],
                            description=source.snapshot["description"])
        resources[name] = source.snapshot["content"]
    data["skills"] = skills
    return host, data, resources


async def active_source(s, space, key):
    row = await s.get(Candidate, (space.id, key))
    source = await s.get(Version, key)
    require(row and row.active and source and source.tenant_id == space.tenant_id
            and source.digest == digest(source.snapshot))
    author = await s.get(UserRow, source.owner_user_id)
    require(author and not author.disabled_at and (author.id == space.owner_user_id
            or await s.get(SpaceMemberRow, (space.id, author.id))))
    return row, source


async def identity(s, state, space, key):
    from core.workspace.evaluation_execution import runtime_revision
    row, source = await active_source(s, space, key)
    binding = binding_for(state, space.tenant_id, space.id)
    rule = binding.releases.get(source.kind)
    require(rule and row.project == binding.project and rule.profile in binding.profiles
            and (source.kind == "AGENT" or rule.host))
    host, data, _ = await composition(s, space, source, rule.host)
    profile = binding.profiles[rule.profile].run
    require(profile["target"]["kind"] == "WORKSPACE_AGENTCORE")
    route = await s.get(Route, (space.id, row.asset_id))
    revision = route.routing.get("regression") if route else None
    dataset = rule.dataset
    if revision and revision["origin"] == dataset and revision["project"] == str(binding.project):
        dataset = revision["target"]
    settings = state.workspace_evaluation_settings
    return dict(tenant=space.tenant_id, team=str(space.id), project=str(binding.project),
                logical=str(row.asset_id), kind=source.kind, source=str(key), content=source.digest,
                host=str(host.id), host_digest=host.digest, dependencies=digest([data["skills"], data["tools"]]),
                generation=len(row.history), model=settings.remote_model_name,
                runtime=runtime_revision(settings), harness="durable-agent-loop.v2",
                requirements=digest(["response-model.v1", rule.model_dump(mode="json"), profile]), dataset=dataset,
                policy=rule.policy, profile=rule.profile)


async def plan(s, state, space, key):
    subject = await identity(s, state, space, key)
    route = await s.get(Route, (space.id, UUID(subject["logical"])))
    baseline = None
    if route and route.routing.get("history"):
        stable = route.routing.get("stable")
        require(stable)
        old = await resolve(s, space, UUID(stable), subject["kind"])
        require(old.source_id != key)
        baseline = await identity(s, state, space, old.source_id)
        require(old.digest == baseline["content"])
    return dict(identity=subject, baseline=baseline)


async def start(state, principal, team, key, request_id):
    from core.workspace.evaluation_execution import TARGET, VERSION
    db = state.workspace_service.database
    client = state.evaluation_client
    async with db.transaction() as s:
        space = (await WorkspaceService.require_write_access_in_session(s, principal, team, manage=True)).space
        binding = binding_for(state, principal.tenant_id, team)
        spec = await plan(s, state, space, key)
        row = await s.get(Candidate, (team, key))
        current = row.evaluation
        if current.get("request") == str(request_id):
            require(current["spec"] == spec)
        if current.get("spec") != spec or current.get("status") in ("FAIL", "BLOCKED") and current["request"] != str(request_id):
            current = dict(request=str(request_id), spec=spec, actor=str(principal.user_id),
                           roles=sorted(principal.roles), status="PENDING", runs={})
            row.evaluation = current
        require(current["actor"] == str(principal.user_id) or current["status"] != "PENDING")
    if current["status"] != "PENDING":
        return current
    runs = {}
    for side, item in spec.items():
        if not item:
            continue
        profile = binding.profiles[item["profile"]].run
        rid = uuid5(UUID(current["request"]), side + digest(item))
        frozen = dict(version=VERSION, tenant=binding.tenant, space=str(team), project=item["project"],
                      user=current["actor"], roles=current["roles"], command=str(rid),
                      definition_digest=digest(item), target={"asset_version":item["source"]},
                      dataset=item["dataset"], profile=item["profile"], runtime_revision=item["runtime"], asset=item)
        frozen["seal"] = hmac.digest(client.secret, ("workspace-execution:" + digest(frozen)).encode(), "sha256").hex()
        body = dict(profile, dataset=item["dataset"],
                    subject=dict(profile["subject"], subject=item["logical"], subject_version=item["source"]),
                    target=dict(profile["target"], id=TARGET, version=VERSION, config=frozen))
        _, reply, _ = await client.send(principal, binding, True, "POST", "/runs", body=body, command=rid)
        runs[side] = reply["id"]
    async with db.transaction() as s:
        space = (await WorkspaceService.require_write_access_in_session(s, principal, team, manage=True)).space
        row = await s.get(Candidate, (team, key))
        require(await plan(s, state, space, key) == spec and row.evaluation["request"] == current["request"])
        if row.evaluation["status"] == "PENDING":
            row.evaluation = dict(current, runs=runs, status="RUNNING")
        return row.evaluation


async def assess(state, principal, team, key):
    db = state.workspace_service.database
    async with db.transaction() as s:
        space = (await WorkspaceService.require_write_access_in_session(s, principal, team, manage=True)).space
        row, _ = await active_source(s, space, key)
        current = row.evaluation
        require(current.get("runs") and current["spec"] == await plan(s, state, space, key))
        binding = binding_for(state, principal.tenant_id, team)
    body = dict(candidate=current["runs"]["identity"], baseline=current["runs"].get("baseline",""),
                policy=current["spec"]["identity"]["policy"])
    _, gate, _ = await state.evaluation_client.send(principal, binding, True, "POST", "/release-gates",
                                                    body=body, command=current["request"])
    async with db.transaction() as s:
        space = (await WorkspaceService.require_write_access_in_session(s, principal, team, manage=True)).space
        row = await s.get(Candidate, (team, key))
        require(row.evaluation == current and current["spec"] == await plan(s, state, space, key))
        require(gate["identity"] == current["spec"]["identity"] and gate.get("baseline") == current["spec"]["baseline"])
        require(gate["project"] == str(binding.project) and gate["request"] == body
                and gate["mode"] == ("REGRESSION" if body["baseline"] else "INITIAL"))
        row.evaluation = dict(current, status=gate["decision"], gate_id=gate["gate_id"],
                              receipt=digest(gate), reasons=gate["reasons"], cases=gate["cases"])
        return row.evaluation


async def verified(state, principal, team, key):
    binding = binding_for(state, principal.tenant_id, team)
    async with state.workspace_service.database.session() as s:
        access = await WorkspaceService.require_access_in_session(s, principal, team)
        row = await s.get(Candidate, (team, key))
        require(row and row.active and row.evaluation.get("status") == "PASS")
        record = row.evaluation
    _, gate, _ = await state.evaluation_client.send(principal, binding, access.can_manage_members,
                              "GET", "/release-gates/" + str(UUID(record["gate_id"])))
    require(gate["decision"] == "PASS" and digest(gate) == record["receipt"])
    return gate


async def check_receipt(s, state, team, key, proof):
    row = await s.get(Candidate, (team, key))
    space = await s.get(SpaceRow, team)
    require(row and row.active and proof and row.evaluation.get("receipt") == digest(proof)
            and row.evaluation["spec"] == await plan(s, state, space, key)
            and row.evaluation["gate_id"] == proof["gate_id"] and proof["decision"] == "PASS")
