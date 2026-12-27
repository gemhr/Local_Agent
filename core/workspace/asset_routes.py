"""团队资产的新增流量准入。已冻结任务只复核发布状态与实时权限。"""
from typing import Literal
from uuid import UUID
from pydantic import Field
from sqlalchemy import select

from core.persistence.models import WorkspaceReleaseRow as Route, SpaceMemberRow, UserRow
from core.workspace.assets import Review, Version, resolve, require, event, validate, digest
from core.workspace.contracts import WorkspaceInput, Name
from core.workspace.service import WorkspaceService, WorkspaceError


class Change(WorkspaceInput):
    request_id: UUID
    version: UUID
    generation: int = Field(ge=0)
    action: Literal["claim", "canary", "pause", "resume", "promote", "rollback", "revoke"]
    members: list[UUID] = Field(default_factory=list, max_length=256)
    reason: Name


def selected(route, user):
    state = route.routing
    canary = state.get("enabled") and user and str(user) in state["members"]
    return state.get("canary" if canary else "stable"), "CANARY" if canary else "STABLE"


async def admission(s, space, user, version):
    if space.kind != "TEAM":
        return {"role": "PERSONAL"}
    route = await s.get(Route, (space.id, version.asset_id))
    if not route:
        raise WorkspaceError("ASSET_NOT_RELEASED", 409, "该资产尚未上线")
    actual, role = selected(route, user)
    if not actual:
        raise WorkspaceError("ASSET_NOT_RELEASED", 409, "当前用户尚无可用版本")
    require(str(version.id) == actual)
    return dict(role=role, generation=route.generation, logical=str(version.asset_id))


async def chosen(s, space, user, logical):
    route = await s.get(Route, (space.id, logical))
    key = selected(route, user)[0] if route else None
    if not key:
        raise WorkspaceError("ASSET_NOT_RELEASED", 409, "当前用户尚无可用版本")
    return UUID(key)


async def eligible(s, state, principal, space, version):
    if version.kind == "AGENT":
        await validate(s, space, principal, version, state.workspace_configuration, state.workspace_mcp)


def replay(route, actor, body):
    if route:
        for record in route.history:
            if record["command"] == str(body.request_id):
                require(record["actor"] == str(actor.user_id) and record["digest"] == digest(body.model_dump(mode="json")))
                return record


async def change(state, principal, team, body):
    from core.workspace.release_evaluation import verified, check_receipt
    db = state.workspace_service.database
    action, key = body.action, str(body.version)
    proof = None
    async with db.transaction() as s:
        space = (await WorkspaceService.require_write_access_in_session(s, principal, team, manage=True)).space
        require(space.kind == "TEAM")
        version = await s.get(Version, body.version)
        require(version and version.space_id == team)
        route = await s.get(Route, (team, version.asset_id))
        prior = replay(route, principal, body)
        if prior:
            return prior
        before = route.routing if route else {}
        reduction = (action == "canary" and before.get("enabled") and before.get("canary") == key
                     and set(map(str, body.members)) <= set(before["members"]))
    if action in ("canary", "resume", "promote") and not reduction:
        proof = await verified(state, principal, team, version.source_id)
    async with db.transaction() as s:
        space = (await WorkspaceService.require_write_access_in_session(s, principal, team, manage=True)).space
        route = await s.get(Route, (team, version.asset_id))
        prior = replay(route, principal, body)
        if prior:
            return prior
        if not route:
            route = Route(space_id=team, asset_id=version.asset_id, tenant_id=space.tenant_id,
                          kind=version.kind, generation=0, routing={}, history=[])
            s.add(route)
        require(body.generation == route.generation and space.kind == "TEAM")
        review = await s.scalar(select(Review).filter_by(space_id=team, published=body.version, state="PUBLISHED"))
        require(review and version.source_id == review.candidate and review.reviewer != review.applicant)
        previous = route.routing
        require(not reduction or before == previous)
        after = dict(previous)
        if proof:
            await check_receipt(s, state, team, version.source_id, proof)
            require(version.digest == proof["identity"]["content"])
        if action != "revoke":
            await resolve(s, space, body.version, version.kind)
        if action not in ("pause", "revoke") and not reduction:
            await eligible(s, state, principal, space, version)
        if action == "revoke":
            review.state = "REVOKED"
            review.history = [*review.history, event(principal, "REVOKED")]
            if key == after.get("canary"):
                after.update(enabled=False, canary=None, members=[])
            if key == after.get("stable"):
                after.update(stable=None, enabled=False, canary=None, members=[])
        elif action == "canary":
            require(body.members and key != after.get("stable"))
            for user_id in set(body.members):
                user = await s.get(UserRow, user_id)
                require(user and user.disabled_at is None and (user_id == space.owner_user_id
                        or await s.get(SpaceMemberRow, (team, user_id))))
            after.update(enabled=True, canary=key, members=sorted(set(map(str, body.members))))
        elif action in ("pause", "resume"):
            require(key == after.get("canary"))
            after["enabled"] = action == "resume"
        else:
            if action == "claim":
                require(review.legacy and not after.get("history"))
            if action == "rollback":
                require(key in after.get("history", []))
            after.update(stable=key, canary=None, enabled=False, members=[],
                         history=list(dict.fromkeys([*after.get("history", []), key])))
        route.generation += 1
        record = dict(**event(principal, action), reason=body.reason, command=str(body.request_id),
                      generation=route.generation, digest=digest(body.model_dump(mode="json")),
                      before=previous, after=after, version=key,
                      source="LEGACY" if review.legacy else "GOVERNED", gate=proof and proof["gate_id"])
        route.routing = after
        route.history = [*route.history, record]
        return record
