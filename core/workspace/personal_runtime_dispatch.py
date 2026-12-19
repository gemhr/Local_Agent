"""个人 Connector 的持久派发，外部 Run 仓库拥有执行终态。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import logging
from uuid import uuid4

from sqlalchemy import delete, func, or_, select

from core.agent_platform.runtime_adapter import DshTurnEvidence, ExecutionResult, RuntimeRequest
from core.persistence.models import (
    ExternalRunRow, PersonalRuntimeDeliveryRow as DeliveryRow, PersonalRuntimeDeviceRow as DeviceRow,
    PersonalRuntimeOperationRow as OperationRow,
    RunControlRow,
)
from core.persistence.errors import PersistenceError
from core.persistence.repositories.runtime import lock_run_scope
from core.runtime.cancellation import CancellationReason
from core.runtime.execution_aggregate import canonical_payload_digest
from core.runtime.run_control import DurableRunControlService
from core.runtime.state import RunStatus, StopReason
from core.workspace.contracts import PersonalRuntimeBinding
from core.workspace.personal_runtime_devices import OFFLINE_AFTER, PersonalRuntimeDevices, device_view
from core.workspace.personal_runtime_protocol import Delivery
from core.workspace.service import WorkspaceError

MAX_DELIVERIES = 96
MAX_ACTIVE_OPERATIONS = 512
POLL_SECONDS = 18
logger = logging.getLogger(__name__)


def _conflict():
    return WorkspaceError("PERSONAL_RUNTIME_COMMAND_CONFLICT", 409, "设备命令或执行证据不匹配")


def _result(run):
    return ExecutionResult(
        run_id=run.run_id, trace_id=run.trace_id, session_id=run.session_id,
        agent_id=run.agent_id, agent_version=run.agent_version, workflow_id=None, workflow_version=None,
        status=RunStatus.FAILED, stop_reason=StopReason.UNHANDLED_ERROR, error_code=None,
        safe_message="", output=None,
    )


class PersonalRuntimeDispatch:
    def __init__(self, database, devices, external_runs, *, dsh_allowed_image=None):
        self.database = database
        self.devices = devices
        self.runs = external_runs
        self.dsh_allowed_image = dsh_allowed_image
        self._polls: set[str] = set()

    async def _active(self, session, device_id):
        return await session.scalar(select(OperationRow).where(
            OperationRow.device_id == device_id, OperationRow.released_at.is_(None),
        ))

    async def enqueue(self, session, principal, space_id, request, configuration, access):
        binding = PersonalRuntimeBinding.model_validate(configuration["agent_config"]["personal_runtime"])
        device = await PersonalRuntimeDevices.require_binding(session, principal, space_id, binding)
        if device_view(device)["status"] != "ONLINE":
            raise WorkspaceError("PERSONAL_RUNTIME_OFFLINE", 409, "个人设备离线")
        if not device.execution_profile:
            raise WorkspaceError("PERSONAL_RUNTIME_PROFILE_REQUIRED", 409, "设备未连接受支持的文本执行 Profile")
        if not self._profile_allowed(device.execution_profile):
            raise WorkspaceError("PERSONAL_RUNTIME_HARNESS_UNSUPPORTED", 409, "设备未使用平台批准的 Harness Profile")
        previous = await self._active(session, device.id)
        if previous is not None:
            await lock_run_scope(session, previous.run_id)
            run = await session.get(ExternalRunRow, previous.run_id)
            if not await self._close_unstarted(session, previous, run, datetime.now(UTC)):
                raise WorkspaceError("PERSONAL_RUNTIME_BUSY", 409, "个人设备有未结算的任务")
            await session.flush()
        await lock_run_scope(session, "personal-runtime:global-admission")
        total = await session.scalar(select(func.count()).select_from(OperationRow).where(OperationRow.released_at.is_(None)))
        if total >= MAX_ACTIVE_OPERATIONS:
            raise WorkspaceError("PERSONAL_RUNTIME_QUEUE_FULL", 429, "个人设备派发队列已满")
        deadline = datetime.now(UTC) + timedelta(seconds=request.timeout_seconds or 120)
        frozen_target = {
            "device_id": device.id, "revision": device.revision, "harness": device.harness,
            "agent_revision": configuration["agent_config"]["revision"], "capability": "text_execution",
            "owner_user_id": str(principal.user_id), "tenant_id": principal.tenant_id, "space_id": str(space_id),
            "profile": device.execution_profile,
        }
        target_digest = canonical_payload_digest(frozen_target)
        wire = {"harness": device.harness, "text": request.input, "deadline": deadline.isoformat(), "target": frozen_target}
        identity = RuntimeRequest(
            agent_id=request.agent_id, agent_version=request.expected_agent_version, input=request.input,
            run_id=request.run_id, runtime_instance_id=device.id, memory_access_context=access,
        )
        result = ExecutionResult(
            run_id=request.run_id, trace_id=str(uuid4()), session_id=request.session_id,
            agent_id=request.agent_id, agent_version=request.expected_agent_version,
            workflow_id=None, workflow_version=None, status=RunStatus.FAILED, stop_reason=StopReason.UNHANDLED_ERROR,
            error_code=None, safe_message="", output=None,
        )
        await self.runs.claim_in_transaction(session, identity, result, target_digest, runtime_kind=device.harness)
        await session.flush()
        session.add(OperationRow(
            id=uuid4(), run_id=request.run_id, device_id=device.id, binding_revision=device.revision,
            request=wire, digest=canonical_payload_digest(wire), deadline_at=deadline,
        ))
        configuration.update(runtime_kind=device.harness, runtime_instance_id=device.id,
                             runtime_execution_digest=target_digest)
        if device.harness == "DSH":
            configuration["runtime_target_id"] = device.id

    def _profile_allowed(self, profile):
        return profile["harness"] == "OPENCODE" or profile.get("image") == self.dsh_allowed_image

    async def _close_unstarted(self, session, operation, run, now):
        control = await session.get(RunControlRow, run.run_id)
        cancelled = bool(control and control.cancel_reason)
        if operation.granted_at is not None or (not cancelled and operation.deadline_at > now):
            return False
        result = replace(
            _result(run), status=RunStatus.CANCELLED if cancelled else RunStatus.FAILED,
            stop_reason=StopReason.USER_CANCELLED if cancelled else StopReason.DEADLINE_EXCEEDED,
            error_code="RUN_CANCELLED" if cancelled else "DEADLINE_EXCEEDED",
        )
        if cancelled:
            run.cancel_reason = control.cancel_reason
            operation.cancel_state = "CONFIRMED"
        await self.runs.finish_locked(session, result)
        operation.released_at = now
        return True

    async def maintain(self):
        while True:
            try:
                await self.reconcile()
            except PersistenceError as error:
                logger.warning("Personal Runtime reconciliation deferred", extra={"error_type": type(error).__name__})
            await asyncio.sleep(3)

    async def reconcile(self):
        now = datetime.now(UTC)
        async with self.database.session() as session:
            runs = list(await session.scalars(select(OperationRow.run_id).join(DeviceRow, DeviceRow.id == OperationRow.device_id)
                .join(ExternalRunRow, ExternalRunRow.run_id == OperationRow.run_id)
                .where(OperationRow.released_at.is_(None), ExternalRunRow.observation_state.in_(("CREATED", "ACTIVE")),
                       or_(OperationRow.deadline_at <= now, DeviceRow.revoked_at.is_not(None), DeviceRow.enabled.is_(False),
                           DeviceRow.last_seen_at.is_(None), DeviceRow.last_seen_at <= now - OFFLINE_AFTER))
                .order_by(OperationRow.deadline_at).limit(MAX_ACTIVE_OPERATIONS)))
        for run_id in runs:
            async with self.database.transaction() as session:
                await lock_run_scope(session, run_id)
                operation = await session.scalar(select(OperationRow).where(OperationRow.run_id == run_id))
                if operation.released_at:
                    continue
                run = await session.get(ExternalRunRow, run_id)
                device = await session.get(DeviceRow, operation.device_id)
                if await self._close_unstarted(session, operation, run, now):
                    continue
                if operation.granted_at and (operation.deadline_at <= now or device_view(device)["status"] != "ONLINE"):
                    await self.runs.observe_unknown_locked(session, run)

    async def cancel(self, run_id):
        async with self.database.transaction() as session:
            await lock_run_scope(session, run_id)
            run = await session.get(ExternalRunRow, run_id)
            operation = await session.scalar(select(OperationRow).where(OperationRow.run_id == run_id))
            if run.terminal_status is not None:
                return False
            intent = await DurableRunControlService.request_cancel_locked(
                session, run_id, CancellationReason.REQUEST_CANCELLED.value,
            )
            run.cancel_reason = intent.reason
            if operation.cancel_state is None:
                operation.cancel_state = "REQUESTED"
                await self.runs.append_locked(session, run_id, "run.progress", {"phase": "personal.cancel_requested"})
            await self._close_unstarted(session, operation, run, datetime.now(UTC))
            return True

    async def poll(self, authorization, generation, check_limits):
        async with self.database.transaction() as session:
            device = await self.devices.authenticate(session, authorization, generation=generation)
            await check_limits(device)
            device_id = device.id
        if device_id in self._polls:
            raise WorkspaceError("PERSONAL_RUNTIME_POLL_ACTIVE", 409, "该设备已有等待中的轮询")
        self._polls.add(device_id)
        try:
            until = asyncio.get_running_loop().time() + POLL_SECONDS
            while True:
                delivery = await self._next(authorization, generation)
                if delivery is not None or asyncio.get_running_loop().time() >= until:
                    return delivery
                await asyncio.sleep(.5)
        finally:
            self._polls.remove(device_id)

    def _authorized(self, device, operation, run, kind):
        # 临时启停只允许已授权操作跨修订对账。投递使用当前连接修订，原请求保持冻结。
        if kind == "START":
            if operation.binding_revision != device.revision:
                return False
        elif kind not in ("QUERY", "CANCEL") or operation.granted_at is None:
            return False
        target = operation.request["target"]
        return (
            device.id == operation.device_id == target["device_id"] == run.instance_id
            and str(device.owner_user_id) == target["owner_user_id"] == run.user_id
            and device.tenant_id == target["tenant_id"] == run.tenant_id
            and str(device.space_id) == target["space_id"]
            and device.harness == target["harness"] == operation.request["harness"] == run.runtime_kind
            and target["revision"] == operation.binding_revision
            and target["capability"] == "text_execution"
            and target["profile"] == device.execution_profile
            and self._profile_allowed(device.execution_profile)
            and canonical_payload_digest(target) == run.target_digest
            and canonical_payload_digest(operation.request) == operation.digest
        )

    async def _next(self, authorization, generation):
        async with self.database.transaction() as session:
            device = await self.devices.authenticate(session, authorization, generation=generation)
            operation = await self._active(session, device.id)
            if operation is None:
                return None
            await lock_run_scope(session, operation.run_id)
            await session.refresh(operation)
            if operation.released_at:
                return None
            run = await session.get(ExternalRunRow, operation.run_id)
            now = datetime.now(UTC)
            if await self._close_unstarted(session, operation, run, now):
                return None
            command = "START"
            if operation.granted_at is not None:
                command = "CANCEL" if run.cancel_reason or operation.deadline_at <= now else "QUERY"
                if run.observation_state == "ACTIVE" and (
                    operation.deadline_at <= now or (device.last_seen_at and now - device.last_seen_at > OFFLINE_AFTER)
                ):
                    await self.runs.observe_unknown_locked(session, run)
            if not self._authorized(device, operation, run, command):
                return None
            delivery = await session.scalar(select(DeliveryRow).where(
                DeliveryRow.operation_id == operation.id, DeliveryRow.generation == generation, DeliveryRow.kind == command,
            ))
            if delivery is None:
                if command == "START":
                    count = await session.scalar(select(func.count()).select_from(DeliveryRow).where(
                        DeliveryRow.operation_id == operation.id, DeliveryRow.kind == "START",
                    ))
                    if count >= MAX_DELIVERIES:
                        return None
                else:
                    # 设备行锁与 Run 锁内只淘汰已失效控制投递，授权与结算事实在操作和 Run 上。
                    await session.execute(delete(DeliveryRow).where(
                        DeliveryRow.operation_id == operation.id, DeliveryRow.generation < generation,
                        DeliveryRow.kind.in_(("QUERY", "CANCEL")),
                    ))
                delivery = DeliveryRow(id=uuid4(), operation_id=operation.id, generation=generation, kind=command)
                session.add(delivery)
            return Delivery(
                id=delivery.id, operation_id=operation.id, run_id=operation.run_id, generation=generation,
                revision=device.revision, digest=operation.digest, kind=command, deadline=operation.deadline_at,
                request=operation.request if command == "START" else None,
            )

    async def receive(self, authorization, message, event, check_limits):
        async with self.database.transaction() as session:
            device = await self.devices.authenticate(session, authorization, generation=message.generation)
            await check_limits(device)
            delivery = await session.get(DeliveryRow, message.delivery_id)
            if delivery is None or delivery.generation != device.generation:
                raise _conflict()
            operation = await session.get(OperationRow, delivery.operation_id)
            if operation.device_id != device.id or operation.digest != message.digest:
                raise _conflict()
            await lock_run_scope(session, operation.run_id)
            await session.refresh(operation)
            run = await session.get(ExternalRunRow, operation.run_id)
            if not self._authorized(device, operation, run, delivery.kind):
                raise _conflict()
            now = datetime.now(UTC)
            if event == "result" and operation.result_digest is not None:
                if operation.result_digest != message.result_digest or self._digest_result(message) != message.result_digest:
                    raise _conflict()
                return {"settled": True}
            if operation.released_at is not None or run.terminal_status is not None:
                raise _conflict()
            if event == "ack":
                if delivery.acked_at is None:
                    delivery.acked_at = now
                    if delivery.kind == "CANCEL":
                        operation.cancel_state = operation.cancel_state or "REQUESTED"
                        if operation.cancel_state == "REQUESTED":
                            operation.cancel_state = "PROPAGATED"
                            await self.runs.append_locked(session, run.run_id, "run.progress", {"phase": "personal.cancel_propagated"})
                return {"acked": True}
            if delivery.acked_at is None:
                raise _conflict()
            if event == "grant":
                control = await session.get(RunControlRow, run.run_id)
                if (delivery.kind != "START" or operation.granted_at or operation.deadline_at <= now
                        or run.cancel_reason or (control and control.cancel_reason) or run.observation_state != "CREATED"
                        or not self._profile_allowed(device.execution_profile)):
                    raise _conflict()
                operation.granted_at = now
                run.observation_state = "ACTIVE"
                lifetime = 30 if run.runtime_kind == "DSH" else 10
                return {"expires_at": min(now + timedelta(seconds=lifetime), operation.deadline_at), "deadline": operation.deadline_at}
            if operation.granted_at is None:
                raise _conflict()
            if event == "bound":
                dsh = run.runtime_kind == "DSH"
                if (not message.session_id.startswith("session-" if dsh else "ses_")
                        or (not dsh and (not message.user_message_id or not message.user_message_id.startswith("msg_")))
                        or (dsh and message.user_message_id and message.user_message_id.startswith("msg_"))):
                    raise _conflict()
                if ((run.external_session_id and run.external_session_id != message.session_id)
                        or (run.user_message_id and message.user_message_id and run.user_message_id != message.user_message_id)):
                    raise _conflict()
                run.external_session_id = message.session_id
                if message.user_message_id:
                    run.user_message_id = message.user_message_id
                return {"bound": True}
            if event == "unknown":
                await self.runs.observe_unknown_locked(session, run)
                return {"unknown": True}
            if event == "cancel_observed":
                if delivery.kind != "CANCEL":
                    raise _conflict()
                state = message.status
                if operation.cancel_state != state:
                    operation.cancel_state = state
                    await self.runs.append_locked(session, run.run_id, "run.progress", {"phase": f"personal.cancel_{state.lower()}"})
                return {"recorded": True}
            return await self._finish(session, operation, run, message, now)

    @staticmethod
    def _digest_result(message):
        facts = message.model_dump(mode="json", exclude={"delivery_id", "generation", "result_digest"})
        if facts["dsh_turn"] is None:
            del facts["dsh_turn"]
        return canonical_payload_digest(facts)

    async def _finish(self, session, operation, run, message, now):
        dsh = run.runtime_kind == "DSH"
        if (run.external_session_id != message.session_id or run.user_message_id != message.user_message_id
                or message.assistant_message_id == message.user_message_id
                or (dsh and (message.assistant_message_id is not None or message.dsh_turn is None))
                or (not dsh and (not (message.assistant_message_id or "").startswith("msg_") or message.dsh_turn is not None))
                or self._digest_result(message) != message.result_digest):
            raise _conflict()
        evidence = None
        if dsh:
            evidence = DshTurnEvidence(**message.dsh_turn.model_dump())
            if (evidence.session_id, evidence.message_id) != (message.session_id, message.user_message_id):
                raise _conflict()
            if not evidence.input_seq < evidence.terminal_seq or (
                message.status == "SUCCEEDED" and (evidence.assistant_seq is None
                    or not evidence.input_seq < evidence.assistant_seq < evidence.terminal_seq)
            ):
                raise _conflict()
        result = replace(_result(run), external_assistant_id=message.assistant_message_id, dsh_turn=evidence)
        if message.status == "SUCCEEDED":
            if not message.text or not message.text.strip() or "\x00" in message.text or len(message.text.encode()) > 16_384:
                raise _conflict()
            result = replace(result, status=RunStatus.SUCCEEDED, stop_reason=StopReason.COMPLETED, output=message.text,
                             output_disposition="NOT_REQUIRED")
            if not dsh:
                operation.result_text = result.output
                await self.runs.append_locked(session, run.run_id, "output.delta", {"text": result.output})
        elif message.text is not None:
            raise _conflict()
        elif message.status == "ABORTED" and run.cancel_reason:
            operation.cancel_state = "CONFIRMED"
            result = replace(result, status=RunStatus.CANCELLED, stop_reason=StopReason.USER_CANCELLED, error_code="RUN_CANCELLED")
        elif message.status == "ABORTED" and operation.deadline_at <= now:
            operation.cancel_state = "CONFIRMED"
            result = replace(result, stop_reason=StopReason.DEADLINE_EXCEEDED, error_code="DEADLINE_EXCEEDED")
        else:
            result = replace(result, error_code=f"{run.runtime_kind}_TASK_FAILED")
        operation.result_digest = message.result_digest
        operation.released_at = now
        await self.runs.finish_locked(session, result)
        return {"settled": True}
