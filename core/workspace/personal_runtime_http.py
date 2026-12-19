"""个人设备管理及版本化 Connector 身份路由。"""

import asyncio
from typing import Annotated, Literal
from uuid import UUID

from anyio import WouldBlock
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.redis_service import RedisUnavailableError
from core.workspace.contracts import Name
from core.workspace.http import Actor
from core.workspace.personal_runtime_protocol import CancelObserved, DshProfile, Identity, OpenCodeProfile, Poll, Receipt, Result
from core.workspace.service import WorkspaceError

workspace_router = APIRouter(prefix="/spaces/{space_id}/personal-runtime-devices")


class CreateDevice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    harness: Literal["OPENCODE", "DSH"]


class PairDevice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    harness: Literal["OPENCODE", "DSH"]


class ConnectDevice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    profile: OpenCodeProfile | DshProfile | None = None


class Heartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    generation: Annotated[int, Field(gt=0, le=2**63 - 1)]


def _service(request):
    service = getattr(request.app.state, "personal_runtime_devices", None)
    if service is None:
        raise WorkspaceError("PERSONAL_RUNTIME_UNAVAILABLE", 503, "个人设备服务不可用")
    return service


async def _rate_limit(limiter, key):
    try:
        async with asyncio.timeout(2):
            decision = await limiter.check(key)
    except (AttributeError, TimeoutError, RedisUnavailableError):
        raise WorkspaceError("RATE_LIMIT_UNAVAILABLE", 503, "设备限流服务不可用") from None
    if not decision.allowed:
        raise WorkspaceError("RATE_LIMIT_EXCEEDED", 429, "设备请求过多")


async def _connection_slot(request: Request):
    if request.url.scheme != "https":
        raise WorkspaceError("PERSONAL_RUNTIME_HTTPS_REQUIRED", 400, "设备连接需要 HTTPS")
    slots = _service(request).connections
    try:
        slots.acquire_nowait()
    except WouldBlock:
        raise WorkspaceError("PERSONAL_RUNTIME_CONNECTION_LIMIT", 429, "设备连接数已达上限") from None
    try:
        await _rate_limit(getattr(request.app.state, "connector_ingress_limiter", None), "personal-runtime:global")
        yield
    finally:
        slots.release()


connector_router = APIRouter(prefix="/connector/v1", dependencies=[Depends(_connection_slot)])


async def _identity_limits(request, device):
    limiter = getattr(request.app.state, "connector_identity_limiter", None)
    await _rate_limit(limiter, f"personal-runtime:owner:{device.tenant_id}:{device.owner_user_id}")
    await _rate_limit(limiter, f"personal-runtime:device:{device.id}")


async def _message(request, model, limit=1024):
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise WorkspaceError("PERSONAL_RUNTIME_INVALID_MESSAGE", 415, "设备消息必须是 JSON")
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise WorkspaceError("PERSONAL_RUNTIME_MESSAGE_TOO_LARGE", 413, "设备消息超限")
                body.extend(chunk)
    except TimeoutError:
        raise WorkspaceError("PERSONAL_RUNTIME_MESSAGE_TIMEOUT", 408, "设备消息读取超时") from None
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise WorkspaceError("PERSONAL_RUNTIME_INVALID_MESSAGE", 422, "设备消息格式错误") from None


@workspace_router.get("")
async def list_devices(space_id: UUID, principal: Actor, request: Request):
    return await _service(request).list(principal, space_id)


@workspace_router.post("", status_code=201)
async def create_device(space_id: UUID, payload: CreateDevice, principal: Actor, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await _service(request).create(principal, space_id, payload.name, payload.harness)


@workspace_router.post("/{device_id}/{operation}")
async def manage_device(
    space_id: UUID, device_id: str, operation: Literal["enable", "disable", "revoke", "rotate"],
    principal: Actor, request: Request, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await _service(request).manage(principal, space_id, device_id, operation)


@connector_router.post("/pair")
async def pair(request: Request, response: Response):
    message = await _message(request, PairDevice)
    response.headers["Cache-Control"] = "no-store"
    return await _service(request).pair(
        request.headers.get("Authorization"), message.harness,
        check_limits=lambda row: _identity_limits(request, row),
    )


@connector_router.post("/connect")
async def connect(request: Request):
    message = await _message(request, ConnectDevice)
    return await _service(request).connect(
        request.headers.get("Authorization"), check_limits=lambda row: _identity_limits(request, row),
        profile=message.profile,
    )


@connector_router.post("/heartbeat")
async def heartbeat(request: Request):
    message = await _message(request, Heartbeat)
    return await _service(request).connect(
        request.headers.get("Authorization"), generation=message.generation,
        check_limits=lambda row: _identity_limits(request, row),
    )


def _dispatch(request):
    dispatch = getattr(request.app.state, "personal_runtime_dispatch", None)
    if dispatch is None:
        raise WorkspaceError("PERSONAL_RUNTIME_UNAVAILABLE", 503, "个人设备派发不可用")
    return dispatch


@connector_router.post("/poll")
async def poll(request: Request, response: Response):
    message = await _message(request, Poll)
    slots = _service(request).poll_connections
    try:
        slots.acquire_nowait()
    except WouldBlock:
        raise WorkspaceError("PERSONAL_RUNTIME_CONNECTION_LIMIT", 429, "设备轮询数已达上限") from None
    response.headers["Cache-Control"] = "no-store"
    try:
        return await _dispatch(request).poll(
            request.headers.get("Authorization"), message.generation, lambda row: _identity_limits(request, row),
        )
    finally:
        slots.release()


@connector_router.post("/receipts/{event}")
async def receipt(
    event: Literal["ack", "grant", "bound", "result", "unknown", "cancel_observed"], request: Request, response: Response,
):
    model = {"bound": Identity, "result": Result, "cancel_observed": CancelObserved}.get(event, Receipt)
    message = await _message(request, model, limit=102400 if event == "result" else 1024)
    response.headers["Cache-Control"] = "no-store"
    return await _dispatch(request).receive(
        request.headers.get("Authorization"), message, event, lambda row: _identity_limits(request, row),
    )
