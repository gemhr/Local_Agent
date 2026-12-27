"""Workspace 配置、版本发布和任务提交的 v1 HTTP 路由。"""

from datetime import datetime
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, Request, Response

from core.workspace.contracts import AgentConfig, AgentTask, AgentUpdate, TaskLaunch, WorkflowCopy, WorkflowEdit, WorkflowPublish
from core.workspace.contracts import RuntimeBind, RuntimeEdit, EvidenceTask, TaskCommand
from core.workspace.contracts import GraphPublication, PublishedGraphTask
from core.workspace.http import Actor
from core.workspace import assets, asset_routes, release_evaluation
from mcp.workspace import WorkspaceMcpBinding

router = APIRouter(prefix="/spaces/{space_id}", tags=["workspace execution"])


@router.get("/mcp-servers")
async def list_mcp_servers(space_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_mcp.list(principal, space_id)


@router.put("/mcp-servers/{server_id}", status_code=204)
async def update_mcp_server(space_id: UUID, server_id: str, binding: WorkspaceMcpBinding, principal: Actor, request: Request):
    await request.app.state.workspace_mcp.update(principal, space_id, server_id, binding)
    return Response(status_code=204)


@router.delete("/mcp-servers/{server_id}", status_code=204)
async def remove_mcp_server(space_id: UUID, server_id: str, principal: Actor, request: Request):
    await request.app.state.workspace_mcp.update(principal, space_id, server_id)
    return Response(status_code=204)


@router.post("/mcp-servers/{server_id}/check")
async def check_mcp_server(space_id: UUID, server_id: str, principal: Actor, request: Request):
    return await request.app.state.workspace_mcp.check(principal, space_id, server_id)


@router.get("/execution-catalog")
async def execution_catalog(space_id: UUID, principal: Actor, request: Request):
    state = request.app.state
    catalog = await state.workspace_configuration.get_catalog(principal, space_id)
    manager = getattr(state, "sandbox_manager", None)
    if manager and manager.formal:
        for agent in catalog["agents"]:
            definition = state.agent_application_service.workspace_text_agent(agent["id"], agent["version"])
            agent["sandbox_available"] = bool({"execute_python", "execute_shell"} & definition.allowed_tools)
    return catalog


@router.get("/runtime-instances")
async def runtime_instances(space_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.get_runtimes(principal, space_id)


@router.get("/runtime-bindings")
async def runtime_bindings(space_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.runtime_bindings.list(principal, space_id)


@router.post("/runtime-bindings", status_code=201)
async def bind_runtime(space_id: UUID, payload: RuntimeBind, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.runtime_bindings.mutate(
        principal, space_id, payload=payload, operation="create",
    )


@router.put("/runtime-bindings/{binding_id}")
async def update_runtime(space_id: UUID, binding_id: UUID, payload: RuntimeEdit, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.runtime_bindings.mutate(
        principal, space_id, binding_id=binding_id, payload=payload, operation="edit",
    )


@router.post("/runtime-bindings/{binding_id}/check")
async def check_runtime(space_id: UUID, binding_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.runtime_bindings.check(principal, space_id, binding_id)


@router.delete("/runtime-bindings/{binding_id}", status_code=204)
async def unbind_runtime(space_id: UUID, binding_id: UUID, principal: Actor, request: Request):
    await request.app.state.workspace_configuration.runtime_bindings.mutate(
        principal, space_id, binding_id=binding_id, operation="remove",
    )
    return Response(status_code=204)


@router.get("/agents")
async def list_agents(space_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.agents(principal, space_id)


@router.get("/agents/{agent_id}")
async def read_agent(space_id: UUID, agent_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.agents(principal, space_id, agent_id)


@router.post("/agents", status_code=201)
async def create_agent(space_id: UUID, payload: AgentConfig, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.save_agent(principal, space_id, payload)


@router.put("/agents/{agent_id}")
async def update_agent(space_id: UUID, agent_id: UUID, payload: AgentUpdate, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.save_agent(principal, space_id, payload, agent_id)


@router.get("/workflows")
async def list_workflows(space_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.workflows(principal, space_id)


@router.get("/workflows/{workflow_id}")
async def read_workflow(space_id: UUID, workflow_id: str, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.workflows(principal, space_id, workflow_id)


@router.post("/workflows", status_code=201)
async def copy_workflow(space_id: UUID, payload: WorkflowCopy, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.copy_workflow(principal, space_id, payload)


@router.put("/workflows/{workflow_id}")
async def update_workflow(space_id: UUID, workflow_id: str, payload: WorkflowEdit, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.save_workflow(principal, space_id, workflow_id, payload)


@router.post("/workflows/{workflow_id}/publish")
async def publish_workflow(space_id: UUID, workflow_id: str, payload: WorkflowPublish, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.publish(principal, space_id, workflow_id, payload.expected_revision)


@router.post("/workflow-graphs/publish", status_code=201)
async def publish_graph(space_id: UUID, payload: GraphPublication, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.publish_graph(principal, space_id, payload)


@router.get("/workflow-graphs")
async def published_graphs(space_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_configuration.published_graphs(principal, space_id)


@router.post("/tasks", status_code=202)
async def create_task(space_id: UUID, payload: TaskLaunch, principal: Actor, request: Request):
    if isinstance(payload, (EvidenceTask, PublishedGraphTask)):
        if request.app.state.workspace_tasks.workflow is None:
            from core.workspace.service import WorkspaceError
            raise WorkspaceError("RUNTIME_NOT_READY", 503, "当前环境未启用 Workflow")
        from core.agent_platform.task_loop import launch
        return await launch(request.app.state.workspace_tasks.workflow, principal, space_id, payload)
    if isinstance(payload, AgentTask):
        return await request.app.state.workspace_tasks.launch_agent(principal, space_id, payload)
    return await request.app.state.workspace_tasks.launch_workflow(principal, space_id, payload)


@router.post("/task-loops/{key}/{action}")
async def task_command(space_id: UUID, key: UUID, action: Literal["resume", "cancel", "approve", "reject"],
                       payload: TaskCommand, principal: Actor, request: Request):
    from core.agent_platform.task_loop import command
    return await command(request.app.state.workspace_tasks.workflow, principal, space_id, str(key), action, payload)


@router.get("/assets")
async def versions(space_id: UUID, principal: Actor, request: Request, version: UUID | None = None,
                   logical: UUID | None = None, before: int | None = None):
    from sqlalchemy import select
    async with request.app.state.workspace_configuration.database.session() as s:
        access = await assets.WorkspaceService.require_access_in_session(s, principal, space_id)
        query = select(assets.Version).filter_by(space_id=space_id)
        if access.space.kind == "TEAM":
            query = query.join(assets.Review, assets.Review.published == assets.Version.id).where(
                assets.Review.state == "PUBLISHED")
        if version:
            query = query.filter(assets.Version.id == version)
        if logical:
            query = query.filter(assets.Version.asset_id == logical)
            if before is not None:
                query = query.filter(assets.Version.number < before)
        versions = [assets.view(v) for v in await s.scalars(query.order_by(assets.Version.number.desc(), assets.Version.id.desc()).limit(50))]
        reviews = []
        if access.can_manage_members:
            for r in await s.scalars(select(assets.Review).filter_by(space_id=space_id)):
                reviews.append(dict(id=r.id, state=r.state, history=r.history, published=r.published,
                                    candidate=assets.view(await s.get(assets.Version, r.candidate))))
        routes = []
        for row in await s.scalars(select(asset_routes.Route).filter_by(space_id=space_id)):
            actual, role = asset_routes.selected(row, principal.user_id)
            routes.append(dict(logical=row.asset_id, kind=row.kind, selected=actual, role=role,
                               generation=row.generation, **(dict(row.routing, events=row.history)
                               if access.can_manage_members else {})))
        candidates = []
        for c in await s.scalars(select(release_evaluation.Candidate).filter_by(space_id=space_id)):
            v = await s.get(assets.Version, c.candidate)
            if access.can_manage_members or v.owner_user_id == principal.user_id:
                candidates.append(dict(candidate=assets.view(v), logical=c.asset_id, active=c.active,
                                       evaluation={k:x for k,x in c.evaluation.items() if k != "roles"}))
        return dict(versions=versions, reviews=reviews, candidates=candidates, routes=routes)


@router.post("/assets/{key}/authorization")
async def authorize_candidate(space_id: UUID, key: UUID, enabled: bool, principal: Actor, request: Request):
    return await release_evaluation.grant(request.app.state, principal, space_id, key, enabled)


@router.post("/assets/{key}/evaluations/{request_id}")
async def evaluate_candidate(space_id: UUID, key: UUID, request_id: UUID, principal: Actor, request: Request):
    return await release_evaluation.start(request.app.state, principal, space_id, key, request_id)


@router.post("/assets/{key}/gate")
async def release_gate(space_id: UUID, key: UUID, principal: Actor, request: Request):
    return await release_evaluation.assess(request.app.state, principal, space_id, key)


@router.post("/asset-routes")
async def set_route(space_id: UUID, principal: Actor, request: Request, body: asset_routes.Change):
    return await asset_routes.change(request.app.state, principal, space_id, body)


@router.post("/assets")
async def freeze_asset(space_id: UUID, principal: Actor, request: Request, body: assets.SkillInput | assets.AgentFreeze):
    state = request.app.state
    return await assets.freeze(state.workspace_configuration, state.workspace_mcp, principal, space_id, body)


@router.post("/publications")
async def submit_asset(space_id: UUID, principal: Actor, request: Request, body: assets.Submit):
    state = request.app.state
    return await assets.submit(state.workspace_configuration, state.workspace_mcp, principal, space_id, body, state=state)


@router.post("/publications/{key}/{action}")
async def review_asset(space_id: UUID, key: UUID, action: Literal["approve", "reject"],
                       principal: Actor, request: Request):
    state = request.app.state
    return await assets.decide(state.workspace_configuration, state.workspace_mcp, principal, space_id, key, action, state=state)


@router.get("/run-quality")
async def quality(space_id: UUID, principal: Actor, request: Request, logical: UUID | None = None,
                  version: UUID | None = None, since: datetime | None = None, until: datetime | None = None,
                  skill: UUID | None = None, role: str | None = None, source: str | None = None, before: UUID | None = None):
    from core.workspace.run_quality import report
    return await report(request.app.state, principal, space_id, logical, version, since, until, skill, role, source, before)


@router.post("/run-quality/{run}/negative")
async def negative_feedback(space_id: UUID, run: UUID, principal: Actor, request: Request):
    from core.workspace.run_quality import negative
    return await negative(request.app.state, principal, space_id, str(run))


@router.post("/run-quality/{run}/review")
async def review_failure(space_id: UUID, run: UUID, principal: Actor, request: Request, body: dict[str, str]):
    from core.workspace.run_quality import review
    return await review(request.app.state, principal, space_id, str(run), body)
