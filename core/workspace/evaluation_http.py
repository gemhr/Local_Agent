"""评测中心的显式产品 API。项目绑定与用户身份由服务端解析。"""

import asyncio
import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field, StringConstraints

from core.workspace.contracts import Identifier, Name, WorkspaceInput
from core.workspace.evaluation_client import segment
from core.workspace.evaluation_execution import ExecutionSelection, TARGET, VERSION, available_targets, freeze_target
from core.workspace.http import Actor
from core.workspace.service import WorkspaceError

router = APIRouter(prefix="/spaces/{space_id}/evaluations", tags=["workspace evaluation"])
Version = Annotated[str, StringConstraints(min_length=1, max_length=255)]
Catalog = Literal["datasets", "runs", "results", "experiments", "gates", "policies"]


class Page(WorkspaceInput):
    limit: int = Field(default=30, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=2048)


class Reference(WorkspaceInput):
    entity_id: UUID
    version: Version


class EvaluationCreate(WorkspaceInput):
    request_id: UUID
    dataset: Reference
    profile: Identifier
    execution: ExecutionSelection | None = None


class DatasetCreate(WorkspaceInput):
    request_id: UUID
    name: Name


class CasePublish(WorkspaceInput):
    request_id: UUID
    version: Version
    body: dict


class DatasetPublish(WorkspaceInput):
    request_id: UUID
    version: Version
    ordered_cases: list[Reference] = Field(min_length=1, max_length=200)


class GateCreate(WorkspaceInput):
    request_id: UUID
    baseline_run: UUID
    candidate_run: UUID
    policy: Reference


class PolicyPublish(WorkspaceInput):
    request_id: UUID
    version: Version
    policy: dict


async def _scope(request, principal, space_id, *, write=False):
    access = await request.app.state.workspace_service.get_space(principal, space_id)
    if any(key not in {"limit", "cursor"} for key in request.query_params):
        raise WorkspaceError("EVALUATION_INVALID_REQUEST", 422, "评测项目由服务端空间绑定解析")
    manage = access.role in {"OWNER", "ADMIN"}
    if write and not manage:
        raise WorkspaceError("EVALUATION_ACCESS_DENIED", 403, "空间成员无评测写权限")
    client = getattr(request.app.state, "evaluation_client", None)
    if client is None:
        if getattr(request.app.state, "evaluation_config_invalid", False):
            raise WorkspaceError("EVALUATION_UNAVAILABLE", 503, "评测部署配置无效")
        raise WorkspaceError("EVALUATION_NOT_CONFIGURED", 404, "当前空间尚未配置评测项目")
    binding = client.bindings.get((principal.tenant_id, space_id))
    if binding is None:
        raise WorkspaceError("EVALUATION_NOT_CONFIGURED", 404, "当前空间尚未配置评测项目")
    return client, binding, manage


async def _send(request, principal, scope, route, *, page=None, body=None, command=None):
    client, binding, manage = scope
    query = page.model_dump(exclude_none=True) if page is not None else None
    upstream = asyncio.create_task(client.send(principal, binding, manage,
        "GET" if command is None else "POST", route, query=query, body=body, command=command,
        request_id=getattr(request.state, "request_id", "")))
    try:
        while not upstream.done():
            if await request.is_disconnected():
                raise WorkspaceError("EVALUATION_CLIENT_DISCONNECTED", 499, "评测请求连接已关闭")
            await asyncio.wait({upstream}, timeout=0.2)
        status, result, request_id = upstream.result()
    finally:
        if not upstream.done():
            upstream.cancel()
            await asyncio.gather(upstream, return_exceptions=True)
    return JSONResponse(result, status, headers={"X-Request-ID": request_id, "Cache-Control": "no-store"})


@router.get("")
async def overview(request: Request, principal: Actor, space_id: UUID):
    scope = await _scope(request, principal, space_id)
    response = await _send(request, principal, scope, "/overview")
    _, binding, manage = scope
    return JSONResponse({
        "project": json.loads(response.body), "space_write": manage, "profiles": [
            {"id": key, "label": profile.label, "online": profile.run["target"].get("kind") == "WORKSPACE_AGENTCORE",
             "mode": {"WORKSPACE_AGENTCORE": "LIVE", "FIXTURE": "FIXTURE", "EVIDENCE_REPLAY": "EVIDENCE_REPLAY"}.get(
                 profile.run["target"].get("kind"), "OTHER")}
            for key, profile in binding.profiles.items()
        ],
    }, headers={"X-Request-ID": response.headers["X-Request-ID"], "Cache-Control": "no-store"})


@router.get("/targets")
async def evaluation_targets(request: Request, principal: Actor, space_id: UUID):
    await _scope(request, principal, space_id)
    return await available_targets(request.app.state, principal, space_id)


class CancelRequest(WorkspaceInput):
    request_id: UUID


@router.post("/runs/{run_id}/cancel")
async def cancel_pending(request: Request, principal: Actor, space_id: UUID, run_id: UUID, payload: CancelRequest):
    scope = await _scope(request, principal, space_id, write=True)
    return await _send(request, principal, scope, f"/runs/{run_id}/cancel", command=payload.request_id, body={})


@router.post("/runs")
async def create_run(request: Request, principal: Actor, space_id: UUID, payload: EvaluationCreate):
    scope = await _scope(request, principal, space_id, write=True)
    profile = scope[1].profiles.get(payload.profile)
    if profile is None:
        raise WorkspaceError("EVALUATION_INVALID_REQUEST", 422, "当前空间没有该评测配置")
    body = {**profile.run, "dataset": payload.dataset.model_dump(mode="json")}
    if body["target"].get("kind") == "WORKSPACE_AGENTCORE":
        if payload.execution is None:
            raise WorkspaceError("EVALUATION_INVALID_REQUEST", 422, "请选择具体 Agent 版本")
        frozen = await freeze_target(request.app.state, scope[0], scope[1], principal, payload.execution, payload)
        body["target"] = {**body["target"], "id": TARGET, "version": VERSION, "config": frozen}
        body["subject"] = {**body["subject"], "subject": payload.execution.id,
                           "subject_version": payload.execution.version}
    elif payload.execution is not None:
        raise WorkspaceError("EVALUATION_INVALID_REQUEST", 422, "当前配置不支持工作台执行目标")
    return await _send(request, principal, scope, "/runs", command=payload.request_id, body=body)


class ReviewAction(WorkspaceInput):
    request_id: UUID
    body: dict


@router.get("/cases/{resource_id}/versions/{version}/summary")
async def case_summary(request: Request, principal: Actor, space_id: UUID, resource_id: UUID, version: Version):
    return await _send(request, principal, await _scope(request, principal, space_id),
                       f"/cases/{resource_id}/versions/{segment(version)}/summary")


@router.get("/reviews")
async def review_queue(request: Request, principal: Actor, space_id: UUID, page: Annotated[Page, Query()]):
    return await _send(request, principal, await _scope(request, principal, space_id), "/reviews", page=page)


@router.get("/reviews/{item_id}/adjudication-view")
async def arbitration(request: Request, principal: Actor, space_id: UUID, item_id: UUID):
    return await _send(request, principal, await _scope(request, principal, space_id),
                       f"/reviews/{item_id}/adjudication-view")


@router.get("/{resource}/records/{item_id}")
async def review_record(request: Request, principal: Actor, space_id: UUID,
                        resource: Literal["reviews", "calibrations"], item_id: UUID):
    return await _send(request, principal, await _scope(request, principal, space_id), f"/{resource}/{item_id}")


@router.post("/reviews/{item_id}/{action}")
async def review_action(request: Request, principal: Actor, space_id: UUID, item_id: UUID,
                        action: Literal["claim", "renew", "release", "annotations", "adjudications", "golden"],
                        payload: ReviewAction):
    scope = await _scope(request, principal, space_id)
    return await _send(request, principal, scope, f"/reviews/{item_id}/{action}",
                       command=payload.request_id, body=payload.body)


@router.post("/governance/{resource}")
async def create_review_record(request: Request, principal: Actor, space_id: UUID,
                               resource: Literal["reviews", "calibrations"], payload: ReviewAction):
    scope = await _scope(request, principal, space_id, write=True)
    return await _send(request, principal, scope, f"/{resource}", command=payload.request_id, body=payload.body)


@router.post("/cases")
async def create_case(request: Request, principal: Actor, space_id: UUID, payload: DatasetCreate):
    scope = await _scope(request, principal, space_id, write=True)
    return await _send(request, principal, scope, "/cases", command=payload.request_id, body={"name": payload.name})


@router.post("/cases/{resource_id}/versions")
async def publish_case(request: Request, principal: Actor, space_id: UUID, resource_id: UUID, payload: CasePublish):
    scope = await _scope(request, principal, space_id, write=True)
    receipt = await _send(request, principal, scope, f"/cases/{resource_id}/versions", command=payload.request_id,
                          body={"version": payload.version, "body": payload.body})
    return JSONResponse({"id": str(resource_id), "version": payload.version}, receipt.status_code,
                        headers={"Cache-Control": "no-store", "X-Request-ID": receipt.headers["X-Request-ID"]})


@router.post("/datasets")
async def create_dataset(request: Request, principal: Actor, space_id: UUID, payload: DatasetCreate):
    scope = await _scope(request, principal, space_id, write=True)
    return await _send(request, principal, scope, "/datasets", command=payload.request_id, body={"name": payload.name})


@router.post("/gates")
async def create_gate(request: Request, principal: Actor, space_id: UUID, payload: GateCreate):
    scope = await _scope(request, principal, space_id, write=True)
    return await _send(request, principal, scope, "/gates", command=payload.request_id, body={
        "baseline": {"kind": "RUN_SET", "runs": [str(payload.baseline_run)]},
        "candidate": {"kind": "RUN_SET", "runs": [str(payload.candidate_run)]},
        "policy": payload.policy.model_dump(mode="json"),
    })


@router.post("/policies")
async def create_policy(request: Request, principal: Actor, space_id: UUID, payload: DatasetCreate):
    scope = await _scope(request, principal, space_id, write=True)
    return await _send(request, principal, scope, "/policies", command=payload.request_id, body={"name": payload.name})


@router.get("/policies/{resource_id}/versions")
async def list_policy_versions(request: Request, principal: Actor, space_id: UUID, resource_id: UUID,
                               page: Annotated[Page, Query()]):
    return await _send(request, principal, await _scope(request, principal, space_id),
        f"/policies/{resource_id}/versions", page=page)


@router.post("/policies/{resource_id}/versions")
async def publish_policy(request: Request, principal: Actor, space_id: UUID, resource_id: UUID, payload: PolicyPublish):
    scope = await _scope(request, principal, space_id, write=True)
    return await _send(request, principal, scope, f"/policies/{resource_id}/versions", command=payload.request_id,
        body={"version": payload.version, "body": payload.policy})


@router.post("/datasets/{resource_id}/versions")
async def publish_dataset(request: Request, principal: Actor, space_id: UUID, resource_id: UUID, payload: DatasetPublish):
    scope = await _scope(request, principal, space_id, write=True)
    cases = [ref.model_dump(mode="json") for ref in payload.ordered_cases]
    return await _send(request, principal, scope, f"/datasets/{resource_id}/versions", command=payload.request_id,
        body={"version": payload.version, "body": {"ordered_cases": cases, "metadata": {}}})


@router.get("/datasets/{resource_id}/versions")
async def list_dataset_versions(request: Request, principal: Actor, space_id: UUID, resource_id: UUID,
                                page: Annotated[Page, Query()]):
    return await _send(request, principal, await _scope(request, principal, space_id),
        f"/datasets/{resource_id}/versions", page=page)


@router.get("/datasets/{resource_id}/versions/{version}")
async def read_dataset_version(request: Request, principal: Actor, space_id: UUID, resource_id: UUID, version: Version):
    return await _send(request, principal, await _scope(request, principal, space_id),
        f"/datasets/{resource_id}/versions/{segment(version)}")


@router.get("/datasets/{resource_id}/versions/{version}/holdout-verification")
async def verify_holdout(request: Request, principal: Actor, space_id: UUID, resource_id: UUID, version: Version):
    return await _send(request, principal, await _scope(request, principal, space_id),
        f"/datasets/{resource_id}/versions/{segment(version)}/holdout-verification")


@router.get("/gates/{resource_id}/regressions")
async def read_regressions(request: Request, principal: Actor, space_id: UUID, resource_id: UUID):
    return await _send(request, principal, await _scope(request, principal, space_id),
        f"/gates/{resource_id}/regressions")


@router.get("/gates/{resource_id}/cases")
async def read_gate_cases(request: Request, principal: Actor, space_id: UUID, resource_id: UUID,
                          page: Annotated[Page, Query()]):
    return await _send(request, principal, await _scope(request, principal, space_id),
        f"/gates/{resource_id}/cases", page=page)


@router.get("/runs/{resource_id}/results")
async def read_run_results(request: Request, principal: Actor, space_id: UUID, resource_id: UUID,
                           page: Annotated[Page, Query()]):
    return await _send(request, principal, await _scope(request, principal, space_id),
        f"/runs/{resource_id}/results", page=page)


@router.get("/{catalog}")
async def list_resources(request: Request, principal: Actor, space_id: UUID, catalog: Catalog,
                         page: Annotated[Page, Query()]):
    return await _send(request, principal, await _scope(request, principal, space_id), f"/{catalog}", page=page)


@router.get("/{catalog}/{resource_id}")
async def read_resource(request: Request, principal: Actor, space_id: UUID, catalog: Catalog, resource_id: UUID):
    return await _send(request, principal, await _scope(request, principal, space_id), f"/{catalog}/{resource_id}")

