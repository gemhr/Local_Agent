"""Native 注册和受信后台，脚本只交给正式 Sandbox Manager。"""

import asyncio
from datetime import UTC, datetime
import json

from pydantic import ValidationError
from sqlalchemy import select

from core.auth import AuthError, Principal
from core.persistence.errors import PersistenceError
from core.persistence.models import UserRow, WorkspaceAgentSubmissionRow
from core.runtime.cancellation import RunCancelledError
from core.runtime.context import RunDeadlineExceededError
from core.runtime.retry import OperationIdempotency
from core.runtime.tool_adapters import ToolAdapter, ToolAdapterInvocationError, ToolAdapterResponse
from core.runtime.tool_contract import (
    SandboxExecutionMode, SandboxExecutionPolicy, SandboxNetworkMode, ToolErrorCategory, ToolExecutionPhase,
    ToolExecutionResult, ToolExecutionSpec, ToolExecutionStatus, ToolInvocation, ToolSideEffectKind, ToolSideEffectState,
    RetryDisposition, build_tool_output, thaw_json,
)
from core.runtime.tool_idempotency import ProviderReconciliationEvidence, ProviderReconciliationResult
from core.runtime.tool_registry import ToolDescriptor, ToolRegistration

from .artifacts import snapshot_artifacts
from .client import WorkerError
from .manager import SandboxError
from .models import SandboxExecutionRow as Execution, SandboxLeaseRow as Lease, SandboxOwnerRow as Owner
from .models import SandboxSnapshotRow as Snapshot
from .worker.contracts import ExecutionInput
from .worker.docker import LIMITS

POLICY_ID = "workspace-checkpointed"
TOOL_NAMES = ("execute_python", "execute_shell")
OUTPUT_LIMIT = 16384
POLICY = SandboxExecutionPolicy(
    policy_id=POLICY_ID, policy_version="1", mode=SandboxExecutionMode.ISOLATED,
    network_mode=SandboxNetworkMode.NO_NETWORK, timeout_seconds=120, memory_bytes=LIMITS["memory_bytes"],
    cpu_units=LIMITS["nano_cpus"] / 1_000_000_000, process_limit=LIMITS["pids"], output_bytes=OUTPUT_LIMIT,
)


def failure(code, *, unknown=False, validation=False):
    return ToolAdapterInvocationError(
        category=(ToolErrorCategory.VALIDATION if validation else
                  ToolErrorCategory.SIDE_EFFECT_UNKNOWN if unknown else ToolErrorCategory.RESOURCE_CONFLICT),
        safe_error_code=code, safe_message="Sandbox 当前无法确认本次执行。" if unknown else "Sandbox 未接纳本次操作。",
        phase=ToolExecutionPhase.VALIDATION if validation else ToolExecutionPhase.INVOCATION,
        side_effect_state=ToolSideEffectState.UNKNOWN if unknown else ToolSideEffectState.NOT_STARTED,
        side_effect_state_authoritative=True, worker_terminated=not unknown, resource_release_pending=unknown,
    )


class SandboxTool(ToolAdapter):
    is_async = True
    include_in_task_tool_candidates = True

    def __init__(self, manager, language):
        self.manager = manager
        self.language = language
        self.spec = ToolExecutionSpec(
            tool_name=f"execute_{language}", side_effect_kind=ToolSideEffectKind.LOCAL_STATE_MUTATION,
            idempotency=OperationIdempotency.IDEMPOTENT, requires_resource_key=False,
            supports_cooperative_cancellation=True, supports_side_effect_checkpoint=False,
            default_timeout_seconds=120, max_output_bytes=OUTPUT_LIMIT, max_concurrency=4, sandbox_policy=POLICY,
        )

    def llm_input_schema(self):
        return {"type": "object", "additionalProperties": False, "required": ["script"],
                "properties": {"script": {"type": "string", "minLength": 1, "maxLength": 16384},
                               "timeout_ms": {"type": "integer", "minimum": 100, "maximum": 120000, "default": 15000}}}

    def build_invocation(self, argument_text):
        try:
            payload = json.loads(argument_text)
            if not isinstance(payload, dict) or payload.keys() - {"script", "timeout_ms"}:
                raise ValueError
            request = ExecutionInput(language=self.language, **({"timeout_ms": 15000} | payload))
        except (ValueError, TypeError, ValidationError):
            raise failure("SANDBOX_ARGUMENTS_INVALID", validation=True) from None
        return ToolInvocation.create(tool_name=self.spec.tool_name,
                                     arguments=request.model_dump(exclude={"language", "deadline_epoch_ms"}))

    async def invoke_once(self, invocation, context):
        raise failure("SANDBOX_BACKEND_UNAVAILABLE")

    async def is_available_to_run(self, context):
        try:
            return await task_principal(self.manager, context) is not None
        except (AuthError, SandboxError):
            return False

    async def reconcile_durable_with_lease(self, record, *, lease, database):
        manager = self.manager
        async with database.transaction() as session:
            await manager._lock(session)
            owner = await session.scalar(select(Owner).where(
                Owner.run_id == lease.run_id, Owner.deployment == manager.worker.deployment,
            ))
            row = await session.scalar(select(Execution).join(Owner, Owner.id == Execution.owner).where(
                Execution.invocation == record.invocation_id, Owner.run_id == lease.run_id,
                Owner.deployment == manager.worker.deployment,
            ))
            if row is None:
                return ProviderReconciliationResult.NOT_COMMITTED
            physical = await session.get(Lease, row.sandbox)
            if row.args_digest != record.arguments_digest or owner.fence > lease.fencing_token:
                return ProviderReconciliationResult.UNKNOWN
            owner.fence = lease.fencing_token
        if row.state in {"RESERVED", "SUBMITTED", "QUIESCING", "PUBLISHING", "INDETERMINATE"}:
            await manager.reconcile_owner(owner, physical)
            async with database.session() as session:
                row = await session.get(Execution, row.id)
        if row.state == "NOT_STARTED":
            return ProviderReconciliationResult.NOT_COMMITTED
        if row.state not in {"SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"}:
            return ProviderReconciliationResult.UNKNOWN
        receipt = row.receipt or {}
        if not receipt.get("termination_confirmed"):
            return ProviderReconciliationResult.UNKNOWN
        data = await result_payload(manager, lease.run_id, physical.generation, manager._execution_view(row))
        result = ToolExecutionResult(
            invocation_id=record.invocation_id, attempt_id=str(row.id), tool_name=record.tool_name,
            status=ToolExecutionStatus[row.state],
            output=build_tool_output(json.dumps(data, ensure_ascii=False), "application/json", OUTPUT_LIMIT),
            safe_summary=f"Sandbox {row.state}", side_effect_state=ToolSideEffectState.COMMITTED,
            idempotency_replayed=True, retry_disposition=RetryDisposition.UNSAFE,
            started_at=record.started_at or record.created_at, completed_at=datetime.now(UTC),
            duration_ms=receipt.get("duration_ms") or 0, retry_index=0, resource_key_digest=record.resource_key_digest,
        )
        return ProviderReconciliationEvidence(ProviderReconciliationResult.COMMITTED, result)


async def task_principal(manager, context):
    access = getattr(context, "memory_access_context", None)
    if not manager.formal or access is None or access.principal_kind != "HUMAN":
        return None
    async with manager.database.transaction() as session:
        task = await session.get(WorkspaceAgentSubmissionRow, context.run_id)
        if (task is None or str(task.owner_user_id) != str(access.user_id) or task.tenant_id != access.tenant_id
                or not task.configuration.get("sandbox") or task.configuration.get("evaluation")
                or task.configuration.get("runtime_kind") != "NATIVE"):
            return None
        user = await session.get(UserRow, task.owner_user_id)
        if user is None:
            return None
        # 使用任务接纳时服务器冻结的授权范围，Manager 会重新检查用户、当前角色和 Space。
        expires = datetime.fromisoformat(task.configuration["sandbox_auth_expires_at"])
        principal = Principal(user.id, user.subject, frozenset(task.configuration["sandbox_roles"]),
                              task.run_id, datetime.now(UTC), expires, tenant_id=task.tenant_id)
        await manager._authorized(session, principal, context.run_id)
        return principal


def registrations(manager):
    return tuple(ToolRegistration(
        ToolDescriptor(name=adapter.spec.tool_name,
                       description=f"在此 Native 任务的隔离 Workspace 中运行 {adapter.language} 脚本。",
                       llm_instructions="只传脚本和执行超时。读取 inputs/，将可下载的 UTF-8 文件写到 artifacts/。"),
        adapter,
    ) for adapter in (SandboxTool(manager, "python"), SandboxTool(manager, "shell")))


class CheckpointedExecutionBackend:
    def __init__(self, manager):
        self.manager = manager

    async def execute(self, *, adapter, invocation, spec, execution_context, invoke_in_process):
        context = execution_context
        manager = self.manager
        if not isinstance(adapter, SandboxTool) or adapter.manager is not manager or not manager.formal:
            raise failure("SANDBOX_BACKEND_UNAVAILABLE")
        lease = context.run_context.durable_lease
        principal = await task_principal(manager, context.run_context)
        if principal is None or lease is None:
            raise failure("SANDBOX_TASK_NOT_EXECUTABLE")
        issued = False
        admitted = False
        acquire_transport_retry = True
        commit_transport_retry = True
        try:
            async with asyncio.timeout(context.remaining_seconds()):
                while True:
                    context.raise_if_cancelled()
                    try:
                        acquired = await manager.acquire_or_get_sandbox(principal, lease, invocation.invocation_id)
                    except (WorkerError, SandboxError) as exc:
                        if not acquire_transport_retry or str(exc) != "WORKER_UNAVAILABLE":
                            raise
                        acquire_transport_retry = False
                        await asyncio.sleep(.2)
                        continue
                    if acquired["state"] == "READY":
                        break
                    if acquired["state"] not in {"QUEUED", "PROVISIONING"}:
                        raise SandboxError("SANDBOX_NOT_READY")
                    await asyncio.sleep(.2)
                request = ExecutionInput(language=adapter.language, **thaw_json(invocation.arguments))
                context.before_side_effect()
                issued = True
                result = await manager.submit_execution(principal, lease, invocation.invocation_id, request,
                                                        budget_seconds=context.remaining_seconds)
                admitted = True
                eid = result["execution_id"]
                while True:
                    context.raise_if_cancelled()
                    if result["state"] in {"QUIESCING", "PUBLISHING"}:
                        try:
                            result = await manager.commit_workspace(principal, eid)
                        except WorkerError as exc:
                            if not commit_transport_retry or str(exc) != "WORKER_UNAVAILABLE":
                                raise
                            commit_transport_retry = False
                            await asyncio.sleep(.2)
                            continue
                    if result["state"] not in {"RESERVED", "SUBMITTED", "QUIESCING", "PUBLISHING", "INDETERMINATE"}:
                        return await self._response(context, lease, acquired, result)
                    await asyncio.sleep(.15)
                    result = await manager.query_execution(principal, eid)
        except (asyncio.CancelledError, RunCancelledError, TimeoutError) as exc:
            if issued:
                context.record_worker_termination(await self._cancel(principal, lease.run_id, invocation.invocation_id))
            if isinstance(exc, TimeoutError) and not isinstance(exc, RunDeadlineExceededError):
                raise RunDeadlineExceededError("Sandbox Tool Attempt 截止时间已到期") from None
            raise
        except (WorkerError, SandboxError, AuthError, PersistenceError) as exc:
            # 这些拒绝在 Manager 的预约事务内产生，后续 Worker PUT 尚未发生。
            capacity = isinstance(exc, SandboxError) and str(exc) in {
                "SANDBOX_OWNER_SNAPSHOT_CAPACITY", "SANDBOX_STAGING_CAPACITY", "SANDBOX_SNAPSHOT_CAPACITY",
                "SANDBOX_EXECUTION_HISTORY_CAPACITY",
            }
            uncertain = issued and (admitted or not capacity)
            if uncertain:
                context.record_worker_termination(await self._cancel(principal, lease.run_id, invocation.invocation_id))
            code = str(exc) if isinstance(exc, (SandboxError, WorkerError)) else "SANDBOX_UNAVAILABLE"
            raise failure(code, unknown=uncertain) from None

    async def _cancel(self, principal, run_id, invocation_id):
        try:
            async with asyncio.timeout(4):
                async with self.manager.database.session() as session:
                    await self.manager._authorized(session, principal, run_id)
                    row = await session.scalar(select(Execution).where(Execution.invocation == invocation_id))
                if row is None:
                    return True
                await self.manager.cancel_execution(principal, row.id)
                while True:
                    observation = await self.manager.query_execution(principal, row.id)
                    if (observation["receipt"] or {}).get("termination_confirmed") is True:
                        return True
                    await asyncio.sleep(.1)
        except (SandboxError, WorkerError, AuthError, PersistenceError, TimeoutError):
            return False

    async def _response(self, context, lease, acquired, result):
        receipt = result["receipt"] or {}
        state = result["state"]
        if state == "UNKNOWN":
            raise failure("SANDBOX_OUTCOME_UNKNOWN", unknown=True)
        context.record_worker_termination(receipt.get("termination_confirmed") is True or state == "NOT_STARTED")
        payload = await result_payload(self.manager, lease.run_id, acquired["generation"], result)
        # 业务收口结果有持久证据。失败结果也保存，避免原调用再次派发。
        return ToolAdapterResponse(json.dumps(payload, ensure_ascii=False), "application/json", f"Sandbox {state}",
                                   status=ToolExecutionStatus.__members__.get(state, ToolExecutionStatus.FAILED),
                                   side_effect_state=ToolSideEffectState.COMMITTED,
                                   provider_operation_id=str(result["execution_id"]))


async def result_payload(manager, run_id, generation, result):
    receipt = result["receipt"] or {}
    state = result["state"]
    version, refs = None, []
    if state == "SUCCEEDED":
        async with manager.database.session() as session:
            snapshot = await session.scalar(select(Snapshot).where(
                Snapshot.execution == result["execution_id"], Snapshot.state == "PUBLISHED",
            ))
        if snapshot is None:
            raise SandboxError("SANDBOX_COMMIT_UNCONFIRMED")
        version = snapshot.version
        refs = [{key: artifact[key] for key in ("snapshot_id", "path", "sha256", "size")}
                for artifact in await snapshot_artifacts(manager, snapshot, run_id)]
    stdout, stderr = (receipt.get(key) or "" for key in ("stdout", "stderr"))
    safe_stdout, safe_stderr = ("".join(c for c in value if ord(c) >= 32 or c in "\n\r\t")
                               for value in (stdout, stderr))
    return dict(
        {key: receipt.get(key) for key in (
            "exit_code", "duration_ms", "termination_confirmed", "resource_release_pending",
        )},
        stdout=safe_stdout, stderr=safe_stderr,
        truncated=bool(receipt.get("truncated") or (stdout, stderr) != (safe_stdout, safe_stderr)),
        execution_id=str(result["execution_id"]), sandbox_id=str(result["sandbox_id"]),
        task_id=run_id, run_id=run_id, generation=generation, status=state, workspace_version=version,
        artifact_refs=refs, error=result["error"],
    )
