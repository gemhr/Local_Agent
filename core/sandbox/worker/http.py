"""独立 Worker HTTP 入口。服务证书验证在 TLS 层完成。"""

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from .contracts import BODY_LIMIT, FORMAL_PROFILE, PREFIX, TASK_PROFILE, ExecutionInput, SandboxInput, WorkspaceCommit, authorize
from .service import Rejected
from .workspace_bundle import WIRE_LIMIT


def _canonical(value: str) -> str:
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise Rejected(404, "RESOURCE_NOT_FOUND")


async def _authenticated(request, worker, key, ttl, *, limit=BODY_LIMIT):
    path = request.url.path
    if (request.scope["raw_path"] != path.encode("utf-8") or request.scope["query_string"]
            or len(request.headers.getlist("x-sandbox-permit")) != 1):
        raise Rejected(401, "PERMIT_REQUIRED")
    try:
        async with asyncio.timeout(5):
            body = bytearray()
            async for chunk in request.stream():
                if len(chunk) + len(body) > limit:
                    raise Rejected(413, "REQUEST_TOO_LARGE")
                body.extend(chunk)
    except TimeoutError:
        raise Rejected(408, "REQUEST_TIMEOUT") from None
    except ClientDisconnect:
        raise Rejected(400, "INCOMPLETE_REQUEST") from None
    try:
        return authorize(request.headers["x-sandbox-permit"], key, ttl, worker.deployment,
                         request.method, path, body, worker.profile,
                         worker.ledger.installation if worker.profile == FORMAL_PROFILE else None), body
    except (ValueError, UnicodeError):
        raise Rejected(401, "PERMIT_INVALID") from None


def create_app(worker, key: bytes, ttl: int = 30):
    @asynccontextmanager
    async def lifespan(_):
        try:
            await worker.start()
            yield
        finally:
            await worker.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=False)

    @app.exception_handler(Rejected)
    async def rejected(_, exc):
        return JSONResponse({"error": exc.code}, status_code=exc.status)

    @app.exception_handler(ValidationError)
    async def invalid(_, __):
        return JSONResponse({"error": "INVALID_PAYLOAD"}, status_code=422)

    async def request_scope(request, sid, eid=None, model=None):
        _canonical(sid)
        if eid is not None:
            _canonical(eid)
        permit, body = await _authenticated(request, worker, key, ttl)
        if model is None and body:
            raise Rejected(422, "REQUEST_BODY_NOT_ALLOWED")
        return permit, model.model_validate_json(body) if model is not None else None

    @app.put(PREFIX + "/sandboxes/{sid}", status_code=202)
    async def create(request: Request, sid: str):
        permit, data = await request_scope(request, sid, model=SandboxInput)
        if data.storage != worker.storage:
            raise Rejected(422, "WORKSPACE_PROFILE_MISMATCH")
        await worker.create(permit, sid)
        return await worker.sandbox_status(permit, sid)

    @app.get(PREFIX + "/sandboxes/{sid}")
    async def sandbox(request: Request, sid: str):
        permit, _ = await request_scope(request, sid)
        return await worker.sandbox_status(permit, sid)

    @app.put(PREFIX + "/sandboxes/{sid}/executions/{eid}", status_code=202)
    async def execute(request: Request, sid: str, eid: str):
        permit, payload = await request_scope(request, sid, eid, ExecutionInput)
        if worker.profile not in {TASK_PROFILE, FORMAL_PROFILE} and payload.deadline_epoch_ms is not None:
            raise Rejected(422, "WORKSPACE_PROFILE_MISMATCH")
        await worker.execute(permit, sid, eid, payload)
        return worker.execution_status(permit, sid, eid)

    @app.get(PREFIX + "/sandboxes/{sid}/executions/{eid}")
    async def execution(request: Request, sid: str, eid: str):
        permit, _ = await request_scope(request, sid, eid)
        return worker.execution_status(permit, sid, eid)

    @app.post(PREFIX + "/sandboxes/{sid}/executions/{eid}/cancel", status_code=202)
    async def cancel(request: Request, sid: str, eid: str):
        permit, _ = await request_scope(request, sid, eid)
        worker.cancel(permit, sid, eid)
        return worker.execution_status(permit, sid, eid)

    @app.get(PREFIX + "/sandboxes/{sid}/usage")
    async def usage(request: Request, sid: str):
        permit, _ = await request_scope(request, sid)
        return await worker.usage(permit, sid)

    @app.post(PREFIX + "/sandboxes/{sid}/reclaim", status_code=202)
    async def reclaim(request: Request, sid: str):
        permit, _ = await request_scope(request, sid)
        worker.reclaim(permit, sid)
        return await worker.sandbox_status(permit, sid)

    @app.get(PREFIX + "/health/live")
    async def live():
        return {"live": True}

    @app.get(PREFIX + "/health/ready")
    async def ready(request: Request):
        if worker.profile == FORMAL_PROFILE:
            permit, body = await _authenticated(request, worker, key, ttl)
            if (body or permit.generation != 1 or permit.fence != 1
                    or any(value.int for value in (permit.owner, permit.sandbox, permit.operation))):
                raise Rejected(403, "PERMIT_SCOPE_MISMATCH")
        state = await worker.readiness()
        return JSONResponse(state, status_code=200 if state["ready"] else 503)

    if worker.profile in {TASK_PROFILE, FORMAL_PROFILE}:
        @app.post(PREFIX + "/sandboxes/{sid}/fence")
        async def fence(request: Request, sid: str):
            permit, _ = await request_scope(request, sid)
            worker.fence(permit, sid)
            return {"fence": permit.fence}

        @app.put(PREFIX + "/sandboxes/{sid}/workspace", status_code=202)
        async def restore(request: Request, sid: str):
            _canonical(sid)
            permit, data = await _authenticated(request, worker, key, ttl, limit=WIRE_LIMIT)
            worker.restore(permit, sid, data)
            return await worker.sandbox_status(permit, sid)

        @app.get(PREFIX + "/sandboxes/{sid}/executions/{eid}/workspace")
        async def export(request: Request, sid: str, eid: str):
            permit, _ = await request_scope(request, sid, eid)
            return Response(await worker.export(permit, sid, eid), media_type="application/json")

        @app.post(PREFIX + "/sandboxes/{sid}/executions/{eid}/commit")
        async def commit(request: Request, sid: str, eid: str):
            permit, data = await request_scope(request, sid, eid, WorkspaceCommit)
            await worker.commit(permit, sid, eid, data.digest)
            return worker.execution_status(permit, sid, eid)

    return app
