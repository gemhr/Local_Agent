"""统一执行入口的 DSH 适配。每个 Run 使用固定镜像中的一次 SDK 执行。"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import logging
import os
from uuid import UUID, uuid4

from sqlalchemy import text

from core.agent_platform.dsh_container import (
    FRAME_LIMIT, DockerUnavailable, DshContainer, attach_container, check_workspace_volume, close_attachment,
    create_container, daemon_identity, reap_attachment, remove_container,
    inspect_image, inspect_workspace_volume,
)
from core.agent_platform.runtime_adapter import (
    DSH_CONFIRMED_OUTPUT_BYTES,
    DshTurnEvidence,
    ExecutionResult,
    RuntimeAdapterError,
    RuntimeRequest,
    RuntimeUpdate,
)
from core.auth import AUTHORIZATION_FORBIDDEN, AuthError
from core.persistence.database import Database
from core.persistence.repositories.external_runs import (
    DshCleanupPending, ExternalRunConflict, ExternalRunRepository, legacy_dsh_absence_unverified,
)
from core.runtime.cancellation import CancellationReason, CancellationSource, RunCancelledError
from core.runtime.execution_aggregate import canonical_payload_digest
from core.runtime.run_registry import ActiveRunControlHandle, RunRegistry
from core.runtime.state import RunStatus, StopReason
from core.settings import DshInstanceSettings


_VERSION = "0.2.2rc2"
_STARTUP = ("DSH_STARTUP_FAILED", "无法启动受信 DSH 实例，请检查镜像、工作卷及执行宿主")
_UNAVAILABLE = ("DSH_INSTALLATION_UNAVAILABLE", "DSH SDK 或 Runtime 缺失，或与批准的固定版本不符")
_UNKNOWN = ("DSH_RESULT_UNKNOWN", "无法确认原 DSH 执行的最终结果")
_CLEANUP_PENDING = ("DSH_RESOURCE_CLEANUP_PENDING", "旧 DSH 容器尚未确认清理")
_OWNER_UNAVAILABLE = ("DSH_OWNER_UNAVAILABLE", "无法确认当前 DSH 执行宿主")
_OWNERSHIP_KEY = 472019538078283786  # 此 AgentCore 数据库的单个 DSH 执行宿主
_OWNER_QUERY = text(f"""
    SELECT pg_backend_pid() WHERE EXISTS (
        SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted AND mode = 'ExclusiveLock'
        AND pid = pg_backend_pid() AND objsubid = 1
        AND classid = {_OWNERSHIP_KEY >> 32} AND objid = {_OWNERSHIP_KEY & 0xffffffff}
    )
""")
logger = logging.getLogger(__name__)


class DshRuntimeAdapter:
    kind = "DSH"
    deployment = "LOCAL"
    capabilities = frozenset({
        "general_chat", "planning", "text_execution", "file_read", "file_write",
        "streaming", "cancel", "result_readback", "structured_output",
    })

    def __init__(self, instance: DshInstanceSettings, *, runs: ExternalRunRepository, run_registry: RunRegistry) -> None:
        self._instance = instance
        self._runs = runs
        self._registry = run_registry
        self._owner_database = None
        self._owner_connection = None
        self._owner_pid = None
        self._owner_check = asyncio.Lock()
        self._owner_check_task: asyncio.Task[None] | None = None
        self._owner_checks_closed = False
        self._owner_lost = False
        self._draining: dict[str, asyncio.Future] = {}
        self._workers: dict[str, asyncio.Task] = {}
        self._closed = False
        self._workflow_volume_run: str | None = None
        self.target_digest = canonical_payload_digest({
            "kind": self.kind, "image": instance.image_id, "workspace": instance.workspace_volume,
            "tenant_id": instance.tenant_id,
            "profile": "sdk", "credential_env": instance.credential_env, "version": _VERSION,
        })
        self.workflow_target_digest = self.target_digest

    @property
    def workspace_revision(self) -> str:
        return canonical_payload_digest({
            "target": self.target_digest, "daemon": self._instance.workspace_daemon_id,
            "volume_identity": self._instance.workspace_volume_identity,
        })

    def allows_workspace(self, space_id) -> bool:
        return space_id in self._instance.workspace_spaces

    @asynccontextmanager
    async def workflow_volume(self, run_id):
        await self._check_owner()
        if self._draining or self._workflow_volume_run is not None:
            raise RuntimeAdapterError("WORKSPACE_RUNTIME_BUSY", "DSH 工作卷正在使用")
        self._workflow_volume_run = run_id
        try:
            yield
        finally:
            self._workflow_volume_run = None

    def owns_workflow_volume(self, run_id) -> bool:
        self._require_owner_available(allow_closing=False)
        return self._workflow_volume_run == run_id

    async def check_workflow_volume_owner(self, run_id):
        await self._check_owner()
        if not self.owns_workflow_volume(run_id):
            raise RuntimeAdapterError("DSH_OWNER_UNAVAILABLE", "无法确认工作流工作卷执行权")

    def workflow_volume_target(self) -> tuple[str, str, str | None]:
        return self._instance.image_id, self._instance.workspace_volume, self._instance.workspace_daemon_id

    @property
    def workspace_shared(self) -> bool:
        return len(self._instance.workspace_spaces) > 1

    async def workspace_environment(self, *, handshake: bool, deadline: float | None = None) -> dict:
        until = min(deadline or float("inf"), asyncio.get_running_loop().time() + (28 if handshake else 5))
        try:
            async with asyncio.timeout_at(until):
                await self._check_owner(deadline=until)
                daemon = await daemon_identity(until)
                volume = await inspect_workspace_volume(self._instance.workspace_volume, until)
                image = await inspect_image(self._instance.image_id, until)
                self._configured_credential()
                if (
                    daemon != self._instance.workspace_daemon_id
                    or (volume.get("Labels") or {}).get("localagent.dsh.workspace-id") != self._instance.workspace_volume_identity
                    or not volume.get("CreatedAt")
                    or (image.get("Id"), image.get("Os"), image.get("Architecture"))
                    != (self._instance.image_id, "linux", "amd64")
                ):
                    raise DockerUnavailable
                if handshake:
                    await self._workspace_handshake(daemon, until)
                return {
                    "volume_generation": canonical_payload_digest({
                        "identity": self._instance.workspace_volume_identity, "created": volume["CreatedAt"],
                    }),
                    "version": _VERSION, "platform": "linux/amd64", "profile": "sdk",
                    "landlock": True if handshake else None,
                }
        except (DockerUnavailable, TimeoutError, ValueError, OSError, RuntimeAdapterError):
            raise RuntimeAdapterError("DSH_ENVIRONMENT_UNAVAILABLE", "DSH 环境检查未通过") from None

    async def _workspace_handshake(self, daemon: str, until: float) -> None:
        ref = DshContainer(str(uuid4()), f"localagent-dsh-run-{uuid4().hex}", self._instance.image_id,
                           daemon_id=daemon, create_started=True)
        process = None
        try:
            await self._check_owner(deadline=until)
            ref.container_id = await create_container(ref, self._instance.workspace_volume, until, offline=True)
            await self._check_owner(deadline=until)
            process = await attach_container(ref.container_id)
            session_id = f"session-{uuid4()}"
            await self._send(process, {"session_id": session_id, "credential": "offline-environment-check"}, until)
            if json.loads(await process.stdout.readline()) != {
                "kind": "ready", "session_id": session_id, "sdk": _VERSION, "runtime": _VERSION,
            }:
                raise DockerUnavailable
        finally:
            if process is not None:
                await close_attachment(process)
                await reap_attachment(process)
            if await remove_container(ref, check_owner=self._check_cleanup_owner) != "ABSENT":
                raise DockerUnavailable

    async def start(self, database: Database) -> None:
        """独占同库 DSH 执行权后才扫描本库已记录的资源。"""
        if self._owner_lost or self._closed:
            raise RuntimeAdapterError(*_OWNER_UNAVAILABLE)
        self._owner_database = Database(replace(database.config, use_null_pool=True))
        self._owner_connection = await self._owner_database.engine.connect()
        await self._owner_connection.execution_options(isolation_level="AUTOCOMMIT")
        self._owner_pid = await self._owner_connection.scalar(text(
            f"SELECT CASE WHEN pg_try_advisory_lock({_OWNERSHIP_KEY}) THEN pg_backend_pid() END"
        ))
        if self._owner_pid is None:
            self._owner_lost = True
            raise RuntimeAdapterError("DSH_OWNER_UNAVAILABLE", "当前数据库已有 DSH 执行宿主")
        rows = await self._runs.recoverable_dsh_runs()
        # 预期残留受已有运行容量限制。分组处理避免启动无界 Docker 调用。
        for offset in range(0, len(rows), 4):
            await asyncio.gather(*(self._recover(row) for row in rows[offset:offset + 4]))

    def _require_owner_available(self, allow_closing: bool) -> None:
        if self._owner_lost:
            raise RuntimeAdapterError(*_OWNER_UNAVAILABLE)
        if self._owner_checks_closed or (self._closed and not allow_closing):
            raise RuntimeAdapterError("RUNTIME_SHUTTING_DOWN", "Runtime 正在关闭")

    @staticmethod
    def _require_run_budget(deadline: float | None, source: CancellationSource | None = None) -> None:
        if source is not None:
            source.token.raise_if_cancelled()
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError

    async def _query_owner(self) -> None:
        try:
            async with asyncio.timeout(2):
                connection = self._owner_connection
                pid = await connection.scalar(_OWNER_QUERY) if connection is not None else None
        except Exception:
            pid = None
        if pid is None or pid != self._owner_pid:
            self._owner_lost = True
            for run_id in tuple(self._draining):
                self._registry.cancel(run_id, CancellationReason.SERVER_SHUTDOWN)

    def _owner_query_done(self, task: asyncio.Task[None]) -> None:
        if self._owner_check_task is task:
            self._owner_check_task = None
        if not task.cancelled():
            task.exception()

    async def _check_owner(self, *, allow_closing: bool = False, deadline: float | None = None,
                           source: CancellationSource | None = None) -> None:
        self._require_run_budget(deadline, source)
        self._require_owner_available(allow_closing)
        if self._owner_connection is not None or self._owner_pid is not None:
            async with self._owner_check:
                self._require_run_budget(deadline, source)
                self._require_owner_available(allow_closing)
                # Run 可取消自己的等待。先前留下的宿主查询结束后，本次再做一次新复核。
                if self._owner_check_task is not None:
                    await asyncio.shield(self._owner_check_task)
                self._require_run_budget(deadline, source)
                self._require_owner_available(allow_closing)
                task = self._owner_check_task = asyncio.create_task(self._query_owner(), name="dsh-owner-check")
                task.add_done_callback(self._owner_query_done)
                await asyncio.shield(task)
        self._require_owner_available(allow_closing)

    async def _check_cleanup_owner(self) -> None:
        await self._check_owner(allow_closing=True)

    async def close(self) -> None:
        self._closed = True
        for run_id in tuple(self._draining):
            self._registry.cancel(run_id, CancellationReason.SERVER_SHUTDOWN)
        if self._draining:
            _, pending = await asyncio.wait(tuple(self._draining.values()), timeout=18)
            if pending:
                for run_id, worker in tuple(self._workers.items()):
                    if self._draining.get(run_id) in pending:
                        worker.cancel()
                _, pending = await asyncio.wait(pending, timeout=3)
                if pending:
                    logger.warning("DSH shutdown drain unconfirmed; durable resources remain recoverable")
        self._owner_checks_closed = True
        async with self._owner_check:
            if self._owner_check_task is not None:
                await asyncio.shield(self._owner_check_task)
            if self._owner_connection is not None:
                await self._owner_connection.close()
                self._owner_connection = None
        if self._owner_database is not None:
            await self._owner_database.close()
            self._owner_database = None

    async def _recover(self, row) -> None:
        await self._check_owner()
        if row.observation_state in {"CREATED", "ACTIVE"}:
            await self._runs.observe_unknown(row.run_id, reason="DETACHED")
        if (resource := row.dsh_resource) is not None and (
            resource["state"] != "REMOVED" or legacy_dsh_absence_unverified(resource)
        ):
            ref = DshContainer(
                row.run_id, resource["name"], resource["image"], resource["container_id"], resource["daemon_id"],
                resource.get("create_started"),
            )
            observed = await remove_container(ref, check_owner=self._check_owner) if ref.daemon_id else "NOT_CREATED"
            await self._check_owner()
            await self._runs.finish_dsh_resource(row.run_id, ref.name, observed, None, container_id=ref.container_id)

    async def cancel_detached(self, row) -> None:
        if self._closed or row.run_id in self._draining:
            return
        try:
            await self._check_owner()
        except RuntimeAdapterError:
            # 取消意图已持久化，由仍持有执行权的应用或下一次启动处理。
            return
        await self._recover(row)

    def require_workflow_access(self, principal) -> None:
        if (
            principal.tenant_id != self._instance.tenant_id
            or (principal.tenant_id, principal.user_id) not in self._instance.allowed_principals
        ):
            raise AuthError(AUTHORIZATION_FORBIDDEN, 403)

    @staticmethod
    def workspace_purposes() -> tuple[str, ...]:
        return ("AGENT_TEXT",)

    def _credential(self, request: RuntimeRequest) -> str:
        if (
            request.runtime_instance_id != self._instance.instance_id or request.agent_id != "core_router"
            or request.workflow_id is not None
            or (request.workflow_dispatch_token is not None and (
                self._workflow_volume_run != request.run_id or request.before_dispatch is None
                or request.workspace_volume_generation is None
            ))
        ):
            raise RuntimeAdapterError("RUNTIME_INSTANCE_PURPOSE_DENIED", "DSH 实例仅供已授权的普通文本任务使用")
        access = request.memory_access_context
        if (
            access is None or access.tenant_id != self._instance.tenant_id
            or (access.tenant_id, UUID(access.user_id)) not in self._instance.allowed_principals
        ):
            raise RuntimeAdapterError(AUTHORIZATION_FORBIDDEN, "调用者未获准使用 DSH 实例")
        return self._configured_credential()

    def _configured_credential(self) -> str:
        if self._instance.credential_env == "LOCAL_AGENT_REMOTE_API_KEY" and (
            os.getenv("LOCAL_AGENT_REMOTE_PROVIDER_KIND", "deepseek").lower() != "deepseek"
            or os.getenv("LOCAL_AGENT_REMOTE_API_BASE_URL", "https://api.deepseek.com").rstrip("/") not in {
                "https://api.deepseek.com", "https://api.deepseek.com/v1", "https://api.deepseek.com/chat/completions",
                "https://api.deepseek.com/v1/chat/completions",
            }
        ):
            raise RuntimeAdapterError(*_STARTUP)
        credential = os.getenv(self._instance.credential_env)
        if not credential or not credential.strip():
            raise RuntimeAdapterError(*_STARTUP)
        return credential

    async def _start(self, ref: DshContainer, deadline: float, *, volume_generation: str | None = None):
        now = asyncio.get_running_loop().time
        async with asyncio.timeout_at(deadline):
            owner = await daemon_identity(deadline)
            await self._check_owner(deadline=deadline)
            await self._runs.bind_dsh_resource(ref.run_id, ref.name, "daemon_id", owner)
            ref.daemon_id = owner
            await check_workspace_volume(self._instance.workspace_volume, deadline)
            if volume_generation is not None:
                environment = await self.workspace_environment(handshake=False, deadline=deadline)
                if environment["volume_generation"] != volume_generation:
                    raise RuntimeAdapterError("WORKSPACE_RUNTIME_DRIFT", "工作卷身份与冻结配置不一致")
            await self._check_owner(deadline=deadline)
            await self._runs.bind_dsh_resource(ref.run_id, ref.name, "create_started", True)
            await self._check_owner(deadline=deadline)
            if now() >= deadline:
                raise TimeoutError
            ref.create_started = True
            container_id = await create_container(ref, self._instance.workspace_volume, deadline)
            ref.container_id = container_id
            await self._runs.bind_dsh_resource(ref.run_id, ref.name, "container_id", container_id)
            await self._check_owner(deadline=deadline)
            if now() >= deadline:
                raise TimeoutError
            return await attach_container(container_id)

    async def _close(self, process, ref: DshContainer, attempted: bool) -> None:
        try:
            acknowledgement = await close_attachment(process) if process is not None else None
            await self._check_cleanup_owner()
            observed = (
                await remove_container(ref, check_owner=self._check_cleanup_owner)
                if attempted and ref.daemon_id is not None else "NOT_CREATED"
            )
            await self._check_cleanup_owner()
            await self._runs.finish_dsh_resource(
                ref.run_id, ref.name, observed, acknowledgement, container_id=ref.container_id,
            )
        except RuntimeAdapterError:
            if not self._owner_lost:
                raise
        finally:
            if process is not None:
                await reap_attachment(process)

    async def _send(self, process, payload: dict, deadline: float, source: CancellationSource | None = None,
                    *, on_write=None, cancelled: asyncio.Task | None = None) -> None:
        self._require_run_budget(deadline, source)
        frame = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(frame) > FRAME_LIMIT:
            raise ValueError("DSH frame exceeds its limit")
        def write():
            self._require_owner_available(allow_closing=False)
            self._require_run_budget(deadline)
            if on_write is not None:
                on_write()
            process.stdin.write(frame)

        async with asyncio.timeout_at(deadline):
            if source is not None and cancelled is not None:
                waiter = asyncio.create_task(self._check_owner(deadline=deadline, source=source))
                try:
                    await asyncio.wait((waiter, cancelled), return_when=asyncio.FIRST_COMPLETED)
                    source.token.raise_if_cancelled()
                    await waiter
                finally:
                    if not waiter.done():
                        waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)
            else:
                await self._check_owner(deadline=deadline, source=source)
            if source is None:
                write()
            else:
                source.token.execute_if_active(write)
            await process.stdin.drain()

    async def _receive(self, process, deadline: float, cancelled: asyncio.Task, source: CancellationSource) -> dict | None:
        pending = asyncio.create_task(process.stdout.readline())
        try:
            async with asyncio.timeout_at(deadline):
                await asyncio.wait((pending, cancelled), return_when=asyncio.FIRST_COMPLETED)
                if not pending.done():
                    source.token.raise_if_cancelled()
                line = pending.result()
                await self._check_owner(allow_closing=True, deadline=deadline)
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        if not line:
            return None
        frame = json.loads(line)
        if not isinstance(frame, dict) or not line.endswith(b"\n"):
            raise ValueError("invalid DSH IPC frame")
        return frame

    @staticmethod
    def _result(frame: dict, identity: ExecutionResult, session_id: str, message_id: str) -> ExecutionResult:
        evidence = DshTurnEvidence(**frame["evidence"])
        if (
            evidence.session_id != session_id or evidence.message_id != message_id
            or not all(type(seq) is int for seq in (evidence.turn, evidence.input_seq, evidence.terminal_seq))
            or evidence.turn < 1 or not 0 <= evidence.input_seq < evidence.terminal_seq < 512
            or type(evidence.model_steps) is not int or not 1 <= evidence.model_steps < 512
            or type(evidence.retry_events) is not int or not 0 <= evidence.retry_events < 512
        ):
            raise ValueError("unbound DSH result")
        if frame["kind"] == "turn_failed" and frame["reason"] in {"error", "blocked", "max-tokens"}:
            return replace(identity, error_code="DSH_TURN_FAILED", safe_message="DSH Turn 以失败终态结束", dsh_turn=evidence)
        if frame["kind"] == "turn_cancelled" and frame["reason"] == "aborted":
            return replace(identity, status=RunStatus.CANCELLED, stop_reason=StopReason.USER_CANCELLED,
                           error_code="RUN_CANCELLED", safe_message="DSH 已确认 Turn 中止", dsh_turn=evidence)
        body = frame.get("body")
        if (
            frame["kind"] != "confirmed" or type(evidence.assistant_seq) is not int
            or not evidence.input_seq < evidence.assistant_seq < evidence.terminal_seq
            or not isinstance(body, str) or not body.strip() or "\x00" in body
            or len(body.encode("utf-8")) > DSH_CONFIRMED_OUTPUT_BYTES
        ):
            raise ValueError("invalid DSH confirmation")
        return replace(identity, status=RunStatus.SUCCEEDED, stop_reason=StopReason.COMPLETED, output=body, dsh_turn=evidence)

    @staticmethod
    def _stopped(identity: ExecutionResult, reason) -> ExecutionResult:
        if reason == CancellationReason.REQUEST_DEADLINE_EXCEEDED:
            return replace(identity, stop_reason=StopReason.DEADLINE_EXCEEDED, error_code="DEADLINE_EXCEEDED",
                           safe_message="执行超过截止时间")
        stop = {
            CancellationReason.SERVER_SHUTDOWN: StopReason.SYSTEM_SHUTDOWN,
            CancellationReason.CLIENT_DISCONNECTED: StopReason.CLIENT_DISCONNECTED,
        }.get(reason, StopReason.USER_CANCELLED)
        return replace(identity, status=RunStatus.CANCELLED, stop_reason=stop, error_code="RUN_CANCELLED",
                       safe_message="执行在派发前取消")

    async def _iterate(self, request: RuntimeRequest, *, observe: bool) -> AsyncGenerator[RuntimeUpdate | ExecutionResult, None]:
        credential = self._credential(request)
        identity = ExecutionResult(
            run_id=request.run_id or str(uuid4()), trace_id=str(uuid4()), session_id=request.session_id or "default",
            agent_id=request.agent_id, agent_version=request.agent_version, workflow_id=None, workflow_version=None,
            status=RunStatus.FAILED, stop_reason=StopReason.UNHANDLED_ERROR, error_code=None, safe_message="", output=None,
        )
        run_id, trace_id = identity.run_id, identity.trace_id
        session_id = f"session-{uuid4()}"
        ref = DshContainer(run_id, f"localagent-dsh-run-{uuid4().hex}", self._instance.image_id)
        await self._check_owner()
        if self._workflow_volume_run is not None and (
            self._workflow_volume_run != run_id or request.workflow_dispatch_token is None
        ):
            raise RuntimeAdapterError("WORKSPACE_RUNTIME_BUSY", "DSH 工作卷正在使用")
        if run_id in self._draining:
            raise RuntimeAdapterError("RUN_ALREADY_ACCEPTED", "Run ID 已被执行占用")
        loop = asyncio.get_running_loop()
        done = self._draining[run_id] = loop.create_future()
        try:
            cancel_reason = await self._runs.claim(
                request, identity, self.target_digest, runtime_kind=self.kind, dsh_resource=ref.record(),
                **({"workflow_target_digest": self.workspace_revision} if request.workflow_dispatch_token else {}),
            )
            async with aclosing(self._run_claimed(request, identity, ref, session_id, credential, cancel_reason, observe)) as events:
                async for event in events:
                    yield event
        except ExternalRunConflict:
            raise RuntimeAdapterError("RUN_ALREADY_ACCEPTED", "Run ID 已被执行占用") from None
        except DshCleanupPending:
            raise RuntimeAdapterError(*_CLEANUP_PENDING) from None
        finally:
            self._draining.pop(run_id, None)
            self._workers.pop(run_id, None)
            done.set_result(None)

    async def _run_claimed(self, request, identity, ref, session_id, credential, cancel_reason, observe):
        run_id, trace_id = identity.run_id, identity.trace_id
        source = CancellationSource()
        if cancel_reason is not None:
            source.cancel(cancel_reason)
        if self._closed:
            source.cancel(CancellationReason.SERVER_SHUTDOWN)
        handle = ActiveRunControlHandle(run_id=run_id, runtime_mode=self.kind, cancellation_source=source, owner="application")
        self._registry.register(handle)
        cancelled = asyncio.create_task(source.token.wait_cancelled())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(request.timeout_seconds or 120, 120)
        startup = min(deadline, loop.time() + 30)
        sent = delivered = attempted = False
        failure_reason = None
        process = None

        def mark_sent():
            nonlocal sent
            # 写入一旦开始，即使随后报错也可能已有外部副作用。
            sent = True

        try:
            try:
                if observe:
                    yield RuntimeUpdate("started", run_id, trace_id)
                self._workers[run_id] = asyncio.current_task()
                source.token.raise_if_cancelled()
                attempted = True
                launching = asyncio.create_task(
                    self._start(ref, startup, volume_generation=request.workspace_volume_generation)
                    if request.workspace_volume_generation is not None else self._start(ref, startup)
                )
                try:
                    async with asyncio.timeout_at(startup):
                        await asyncio.wait((launching, cancelled), return_when=asyncio.FIRST_COMPLETED)
                    if launching.done():
                        process = launching.result()
                    source.token.raise_if_cancelled()
                finally:
                    if not launching.done():
                        launching.cancel()
                    outcome, = await asyncio.gather(launching, return_exceptions=True)
                    if process is None and not isinstance(outcome, BaseException):
                        process = outcome
                await self._send(process, {"session_id": session_id, "credential": credential}, startup, source,
                                 cancelled=cancelled)
                ready = await self._receive(process, startup, cancelled, source)
                source.token.raise_if_cancelled()
                if ready == {"kind": "unavailable"}:
                    raise RuntimeAdapterError(*_UNAVAILABLE)
                if ready != {"kind": "ready", "session_id": session_id, "sdk": _VERSION, "runtime": _VERSION}:
                    raise RuntimeAdapterError(*_STARTUP)
                async with asyncio.timeout_at(deadline):
                    await self._check_owner(deadline=deadline, source=source)
                    await self._runs.bind_session(run_id, session_id)
                    source.token.raise_if_cancelled()
                    await self._check_owner(deadline=deadline, source=source)
                    cancel_reason = await (
                        self._runs.dispatch(run_id, before_dispatch=request.before_dispatch)
                        if request.before_dispatch is not None else self._runs.dispatch(run_id)
                    )
                if cancel_reason is not None:
                    raise RunCancelledError(cancel_reason)
                await self._send(process, {"text": request.input}, deadline, source,
                                 on_write=mark_sent, cancelled=cancelled)
                ack = await self._receive(process, deadline, cancelled, source)
                if not ack or ack.get("kind") != "accepted" or ack.get("session_id") != session_id:
                    raise ValueError("missing DSH prompt receipt")
                message_id = ack["message_id"]
                if str(UUID(message_id)) != message_id:
                    raise ValueError("invalid DSH prompt receipt")
                async with asyncio.timeout_at(deadline):
                    await self._check_owner(allow_closing=True, deadline=deadline)
                    await self._runs.bind_dsh_prompt(run_id, session_id, message_id)
                last_seq = -1
                while True:
                    frame = await self._receive(process, deadline, cancelled, source)
                    if not frame:
                        raise ValueError("DSH closed without a terminal frame")
                    if frame.get("kind") != "tool":
                        break
                    tool, phase, seq = frame["name"], frame["phase"], frame["seq"]
                    if (
                        tool not in {"read", "write", "edit"} or phase not in {"call", "completed", "failed"}
                        or type(seq) is not int or not last_seq < seq < 512
                    ):
                        raise ValueError("unexpected DSH tool update")
                    last_seq = seq
                    if observe:
                        yield RuntimeUpdate("control_delta", run_id, trace_id, f"tool.{tool}.{phase}")
                result = self._result(frame, identity, session_id, message_id)
                async with asyncio.timeout_at(deadline):
                    # 收到绑定终态后仍核对单帧、正常退出。迟到取消不会丢弃已取得的外部事实。
                    if await process.stdout.readline():
                        raise ValueError("multiple DSH terminal frames")
                    if await process.wait():
                        raise ValueError("DSH host failed to close normally")
            except (RunCancelledError, TimeoutError) as exc:
                reason = exc.reason if isinstance(exc, RunCancelledError) else CancellationReason.REQUEST_DEADLINE_EXCEEDED
                failure_reason = str(reason.value if isinstance(reason, CancellationReason) else reason)
                if sent:
                    raise RuntimeAdapterError(*_UNKNOWN) from None
                result = self._stopped(identity, reason)
            except (DockerUnavailable, OSError, ValueError, TypeError, KeyError, ExternalRunConflict):
                raise RuntimeAdapterError(*(_UNKNOWN if sent else _STARTUP)) from None
            finally:
                await self._close(process, ref, attempted)
                if (
                    not self._owner_lost and failure_reason is not None
                    and failure_reason != CancellationReason.REQUEST_DEADLINE_EXCEEDED
                ):
                    await self._runs.remember_cancel(run_id, failure_reason)
            if self._owner_lost and result.dsh_turn is None:
                raise RuntimeAdapterError(*_OWNER_UNAVAILABLE)
            if observe and result.output is not None:
                yield RuntimeUpdate("output_delta", run_id, trace_id, result.output)
            delivered = True
            yield result
        except RuntimeAdapterError as exc:
            if self._owner_lost:
                delivered = True
                raise RuntimeAdapterError(*(_UNKNOWN if sent else _OWNER_UNAVAILABLE)) from None
            if sent:
                await self._runs.observe_unknown(run_id, reason=failure_reason)
            else:
                await self._runs.finish(replace(identity, error_code=exc.error_code, safe_message=exc.safe_message))
            delivered = True
            raise
        finally:
            try:
                if not delivered and not self._owner_lost:
                    if sent:
                        await self._runs.observe_unknown(run_id, reason="STREAM_CLOSED")
                    else:
                        await self._runs.finish(self._stopped(identity, CancellationReason.CLIENT_DISCONNECTED))
            finally:
                cancelled.cancel()
                await asyncio.gather(cancelled, return_exceptions=True)
                handle.mark_completed()
                self._registry.unregister(run_id)

    async def execute(self, request: RuntimeRequest) -> ExecutionResult:
        async with aclosing(self._iterate(request, observe=False)) as events:
            return await anext(events)

    async def stream(self, request: RuntimeRequest) -> AsyncGenerator[RuntimeUpdate | ExecutionResult, None]:
        async with aclosing(self._iterate(request, observe=True)) as events:
            async for event in events:
                yield event
