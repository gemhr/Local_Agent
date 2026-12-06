"""Workspace 聊天会话的读取及交互路由。"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from pydantic import Field
from sqlalchemy import select

from core.persistence.models import RuntimeModelInvocationRow
from core.workspace.contracts import Instruction, Name, WorkspaceInput
from core.workspace.http import Actor
from core.workspace.chat import MAX_ATTACHMENT_BYTES
from core.workspace.observations import run_result
from core.workspace.service import WorkspaceError

router = APIRouter(prefix="/spaces/{space_id}/chat-sessions", tags=["workspace chat"])


class WorkspaceChatTurn(WorkspaceInput):
    run_id: UUID
    input: Instruction
    attachment_ids: list[UUID] = Field(default_factory=list, max_length=3)
    use_knowledge: bool = False


class ChatSessionCreate(WorkspaceInput):
    session_id: UUID
    title: Name = "新会话"
    model_profile: str = Field(default="default", max_length=32)


@router.get("/model-profiles")
async def model_profiles(space_id: UUID, principal: Actor, request: Request):
    await request.app.state.workspace_service.get_space(principal, space_id)
    return [{"id": key, "label": label} for key, label in request.app.state.workspace_chat.model_profiles.items()]


@router.get("")
async def list_sessions(space_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_chat.list(principal, space_id)


@router.post("", status_code=201)
async def create_session(space_id: UUID, payload: ChatSessionCreate, principal: Actor, request: Request):
    return await request.app.state.workspace_chat.create(principal, space_id, payload.session_id, payload.title,
                                                         payload.model_profile)


@router.post("/{session_id}/attachments", status_code=201)
async def upload_attachment(space_id: UUID, session_id: UUID, principal: Actor, request: Request,
                            name: Annotated[str, Query(min_length=1, max_length=120)]):
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > MAX_ATTACHMENT_BYTES:
            raise WorkspaceError("CHAT_ATTACHMENT_INVALID", 413, "附件超过 16 KiB")
        body.extend(part)
    result = await request.app.state.workspace_chat.upload(principal, space_id, session_id, name, body)
    return result


@router.get("/{session_id}/attachments/{attachment_id}")
async def read_attachment(space_id: UUID, session_id: UUID, attachment_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_chat.attachment(principal, space_id, session_id, attachment_id)


@router.delete("/{session_id}/attachments/{attachment_id}", status_code=204)
async def delete_attachment(space_id: UUID, session_id: UUID, attachment_id: UUID, principal: Actor, request: Request):
    await request.app.state.workspace_chat.attachment(principal, space_id, session_id, attachment_id, delete=True)
    return Response(status_code=204)


@router.get("/{session_id}")
async def session_state(space_id: UUID, session_id: UUID, principal: Actor, request: Request, before: UUID | None = None):
    state = request.app.state
    chat = state.workspace_chat
    result = await chat.state(principal, space_id, session_id, before=str(before) if before else None)
    for turn in result["turns"]:
        if turn["status"] == "SUCCEEDED":
            confirmed = await run_result(chat.database, state.agent_application_service, turn["run_id"], kind="NATIVE")
            turn["output"] = confirmed.get("output")
    confirmed_ids = [turn["run_id"] for turn in result["turns"] if turn["status"] == "SUCCEEDED"]
    if confirmed_ids:
        async with chat.database.session() as session:
            rows = (await session.execute(select(
                RuntimeModelInvocationRow.run_id, RuntimeModelInvocationRow.usage_evidence,
            ).where(RuntimeModelInvocationRow.run_id.in_(confirmed_ids)))).all()
        usages: dict[str, list[int | None]] = {}
        for run_id, evidence in rows:
            usage = evidence.get("provider_usage", {})
            count = usage.get("counts", {}).get("total_tokens") if usage.get("quality") == "ACTUAL" else None
            usages.setdefault(run_id, []).append(count if type(count) is int and count >= 0 else None)
        for turn in result["turns"]:
            counts = usages.get(turn["run_id"], [])
            if counts and None not in counts:
                turn["total_tokens"] = sum(count for count in counts if count is not None)
    return result


@router.post("/{session_id}/wake")
async def wake_session(space_id: UUID, session_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_chat.state(principal, space_id, session_id, action="wake")


@router.post("/{session_id}/activity")
async def chat_activity(space_id: UUID, session_id: UUID, principal: Actor, request: Request):
    return await request.app.state.workspace_chat.state(principal, space_id, session_id, action="activity")
