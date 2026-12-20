"""任务、审批与 Run 观察接口。任务操作沿用原路由。"""

from dataclasses import asdict
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response

from core.workspace.http import Actor
from core.workspace.observations import approval_page, run_result, task_detail, task_page


router = APIRouter(tags=["workspace observation"])
Kind = Literal["AGENT", "WORKFLOW"]
TaskStatus = Literal["PENDING", "RUNNING", "WAITING_APPROVAL", "AWAITING_OWNER", "PAUSED", "UNKNOWN",
                     "SUCCEEDED", "FAILED", "REJECTED", "CANCELLING", "CANCELLED"]


@router.get("/workspace/tasks")
async def tasks(request: Request, principal: Actor, space_id: UUID | None = None, kind: Kind | None = None,
                status: TaskStatus | None = None, mine: bool = False,
                offset: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100)):
    return await task_page(request.app.state.workspace_service.database, principal, space_id=space_id,
                           kind=kind, status=status, mine=mine, offset=offset, limit=limit)


@router.get("/workspace/tasks/{kind}/{task_id}")
async def detail(request: Request, principal: Actor, kind: Kind, task_id: UUID):
    state = request.app.state
    result = await task_detail(state.workspace_service.database, state.agent_application_service, state.workflow_service,
                               state.authorization_service, principal, kind, str(task_id))
    manager = getattr(state, "sandbox_manager", None)
    if kind == "AGENT" and result["owner_user_id"] == principal.user_id and manager and manager.formal:
        from core.sandbox.artifacts import product_status
        from core.sandbox.manager import SandboxError
        try:
            status = await product_status(manager, principal, str(task_id))
        except SandboxError:
            status = {"state": "INDETERMINATE", "executions": [], "artifacts": []}
        if status is not None:
            result["sandbox"] = status
    return result


@router.get("/workspace/tasks/AGENT/{task_id}/sandbox-artifacts/{snapshot_id}")
async def sandbox_artifact(request: Request, principal: Actor, task_id: UUID, snapshot_id: UUID,
                           path: str = Query(min_length=1, max_length=259)):
    from core.sandbox.artifacts import download
    from core.sandbox.manager import SandboxError
    state = request.app.state
    await state.authorization_service.authorize(principal, "RUN", str(task_id), "READ")
    manager = getattr(state, "sandbox_manager", None)
    item = None
    if manager and manager.formal:
        try:
            item = await download(manager, principal, str(task_id), snapshot_id, path)
        except SandboxError as exc:
            if str(exc) != "SANDBOX_TASK_NOT_FOUND":
                raise HTTPException(503, "SANDBOX_ARTIFACT_UNAVAILABLE") from None
    if item is None:
        raise HTTPException(404, "SANDBOX_ARTIFACT_NOT_FOUND")
    content, media_type = item
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{path.rsplit("/", 1)[-1]}"',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
    })


@router.get("/workspace/approvals")
async def approvals(request: Request, principal: Actor, space_id: UUID | None = None,
                    status: Literal["PENDING", "APPROVED", "REJECTED", "INVALIDATED", "AWAITING_OWNER"] | None = None,
                    offset: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100)):
    return await approval_page(request.app.state.workspace_service.database, principal, space_id=space_id,
                               status=status, offset=offset, limit=limit)


@router.get("/runs/{run_id}/events/history")
async def history(request: Request, principal: Actor, run_id: str, after_cursor: int = Query(0, ge=0, le=2**53 - 1),
                  limit: int = Query(50, ge=1, le=100)):
    state = request.app.state
    await state.authorization_service.authorize(principal, "RUN", run_id, "SUBSCRIBE", share_workspace_read=True)
    if state.client_event_feed is None:
        raise HTTPException(503, "CLIENT_EVENT_FEED_UNAVAILABLE")
    if after_cursor:
        previous = await state.client_event_feed.read_after(run_id, after_cursor - 1, 1)
        if not previous or previous[0].cursor != after_cursor:
            raise HTTPException(410, "CLIENT_EVENT_CURSOR_UNAVAILABLE")
    events = await state.client_event_feed.read_after(run_id, after_cursor, limit + 1)
    items = events[:limit]
    return {"run_id": run_id, "events": [asdict(event) for event in items],
            "next_cursor": items[-1].cursor if items else after_cursor, "has_more": len(events) > limit}


@router.get("/runs/{run_id}/confirmed-result")
async def confirmed_result(request: Request, principal: Actor, run_id: str):
    state = request.app.state
    await state.authorization_service.authorize(principal, "RUN", run_id, "READ", share_workspace_read=True)
    return await run_result(state.workspace_service.database, state.agent_application_service, run_id)


@router.get("/workspace/tasks/WORKFLOW/{task_id}/events")
async def task_events(request: Request, principal: Actor, task_id: UUID, after_cursor: int = Query(0, ge=0)):
    """短连接补流，每次读回都经过工作台的当前权限检查。"""
    import json
    view = await detail(request, principal, "WORKFLOW", task_id)
    loop = view.get("loop")
    if not loop:
        raise HTTPException(404)
    if after_cursor > loop["revision"]:
        raise HTTPException(409, "TASK_CURSOR_INVALID")
    frames = [f"id: {event['sequence']}\ndata: {json.dumps(event)}\n\n"
              for event in loop["events"] if event["sequence"] > after_cursor]
    return Response("".join(frames), media_type="text/event-stream", headers={"Cache-Control": "no-store"})
