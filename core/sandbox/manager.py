"""Sandbox 控制面。业务准入、Slot 和快照发布以 PostgreSQL 为权威。"""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
import hashlib
import logging
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from core.persistence.errors import PersistenceError
from core.persistence.models import (
    DurableApprovalRow, DurableToolInvocationRow, RunControlRow, RuntimeModelInvocationRow,
    RuntimeRunExecutionRow, RuntimeStepExecutionRow, SpaceRow, UserRow,
    WorkspaceAgentSubmissionRow,
)
from core.persistence.repositories.runtime import lock_run_scope
from core.persistence.repositories.spaces import SpaceRepository
from core.runtime.tool_contract import canonical_json_digest
from core.workspace.service import WorkspaceService

from .client import WorkerError, wire
from .models import SandboxExecutionRow as Execution, SandboxLeaseRow as Lease
from .models import SandboxOwnerRow as Owner, SandboxSnapshotRow as Snapshot
from .worker.contracts import ExecutionInput
from .worker.workspace_bundle import WorkspaceInvalid, pack, validate

LOG = logging.getLogger(__name__)
ADMISSION_TIMEOUT = 8
ACTIVE = ("RESERVED", "SUBMITTED", "QUIESCING", "PUBLISHING", "INDETERMINATE")
TERMINAL_RUN = ("SUCCEEDED", "FAILED", "CANCELLED", "BLOCKED")
STAGING = ("RESERVED", "STAGED", "VALIDATED")
SANDBOX_CONSTRAINTS = {
    "uq_sandbox_owner_run", "uq_sandbox_owner_generation", "uq_sandbox_owner_live",
    "uq_sandbox_active_execution", "uq_sandbox_snapshot_store_slot",
    "sandbox_leases_create_intent_key", "sandbox_executions_invocation_key",
    "sandbox_executions_operation_key", "sandbox_snapshots_execution_key",
}


class SandboxError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Limits:
    slots: int = 4
    user_slots: int = 1
    queue: int = 8
    user_queue: int = 2
    wait_seconds: int = 10
    idle_seconds: int = 120
    owner_snapshots: int = 8
    staging: int = 4

    def __post_init__(self):
        if not (1 <= self.user_slots <= self.slots <= 4 and 1 <= self.user_queue <= self.queue <= 32
                and 1 <= self.wait_seconds <= 10 and self.idle_seconds >= 1
                and 1 <= self.owner_snapshots <= 32 and 1 <= self.staging <= 4):
            raise ValueError("invalid Sandbox limits")


class SandboxManager:
    def __init__(self, database, worker, store, limits=Limits(), *, formal=False, tool_approval_required=True):
        self.database, self.worker, self.store, self.limits = database, worker, store, limits
        self.maintenance = None
        self.formal = formal
        self.tool_approval_required = tool_approval_required
        self.initial_reconciled = False
        self.admission_probe = None
        self.admission_started = 0.0
        self._admission_state("INITIALIZING" if formal else "DISABLED")

    def _admission_state(self, state, reason=None):
        previous = getattr(self, "admission", {})
        if self.formal and (previous.get("state"), previous.get("reason")) != (state, reason):
            LOG.info("Sandbox admission mode=checkpointed state=%s reason=%s", state, reason)
        self.admission = {"mode": "checkpointed" if self.formal else "validation",
                          "state": state, "ready": state == "READY", "reason": reason,
                          "initial_reconciled": self.initial_reconciled, "observed_at": time.time()}
        return self.admission.copy()

    async def _bind_store(self, session):
        authority = await session.scalar(text(
            "SELECT system_identifier::text || ':' || oid::text FROM pg_control_system(), pg_database "
            "WHERE datname = current_database()"
        ))
        if not authority:
            raise SandboxError("SANDBOX_DATABASE_IDENTITY_UNAVAILABLE")
        await asyncio.to_thread(self.store.bind, authority)

    async def _dependencies(self):
        async with self.database.session() as s:
            revisions = set((await s.scalars(text("SELECT version_num FROM alembic_version"))).all())
            if revisions not in ({"0060_sandbox_manager"}, {"0065_workspace_asset_versions"}, {"0066_workspace_releases"}):
                raise SandboxError("SANDBOX_DATABASE_SCHEMA_MISMATCH")
            indexes = set((await s.scalars(text(
                "SELECT i.relname FROM pg_index p JOIN pg_class i ON i.oid = p.indexrelid "
                "WHERE p.indrelid IN ('sandbox_owners'::regclass, 'sandbox_leases'::regclass, "
                "'sandbox_executions'::regclass, 'sandbox_snapshots'::regclass) "
                "AND p.indisunique AND p.indisvalid AND p.indisready"
            ))).all())
            if not SANDBOX_CONSTRAINTS <= indexes:
                raise SandboxError("SANDBOX_DATABASE_SCHEMA_MISMATCH")
            unsafe = await s.scalar(select(Lease.id).join(Owner, Owner.id == Lease.owner).where(
                Owner.deployment == self.worker.deployment, Lease.released_at.is_(None),
                ((Lease.safe_error.is_not(None)) | (Lease.state == "UNKNOWN")
                 | (Lease.worker != self.worker.installation) | (Lease.daemon != self.worker.daemon)),
            ).limit(1))
            if unsafe or await s.scalar(select(Execution.id).join(Owner, Owner.id == Execution.owner).where(
                Owner.deployment == self.worker.deployment, Execution.state == "INDETERMINATE",
            ).limit(1)):
                raise SandboxError("SANDBOX_RECONCILIATION_REQUIRED")
            rows = (await s.scalars(select(Snapshot).where(Snapshot.store == self.store.id)
                                    .order_by(Snapshot.slot).limit(self.store.slots + 1))).all()
            invalid_head = await s.scalar(select(Owner.id).outerjoin(Snapshot, Snapshot.id == Owner.current_snapshot)
                                          .where(Owner.deployment == self.worker.deployment,
                                                 Owner.current_snapshot.is_not(None),
                                                 (Snapshot.id.is_(None) | (Snapshot.owner != Owner.id)
                                                  | (Snapshot.store != self.store.id)
                                                  | (Snapshot.state != "PUBLISHED"))).limit(1))
            foreign_slot = await s.scalar(select(Snapshot.id).join(Owner, Owner.id == Snapshot.owner)
                                          .where(Owner.deployment == self.worker.deployment,
                                                 Snapshot.store != self.store.id).limit(1))
            if invalid_head or foreign_slot or len(rows) > self.store.slots or any(row.slot != i for i, row in enumerate(rows)):
                raise SandboxError("SANDBOX_ARENA_SLOT_MISMATCH")
            try:
                await asyncio.to_thread(self.store.check)
                await self._bind_store(s)
                await asyncio.to_thread(self._check_snapshots, rows)
            except (OSError, ValueError, WorkspaceInvalid):
                raise SandboxError("SANDBOX_ARENA_UNAVAILABLE") from None

    def _check_snapshots(self, rows):
        for row in rows:
            if row.state in {"PUBLISHED", "VALIDATED"}:
                self.store.read(row.slot, row.wire_bytes, row.manifest_digest)
            elif row.state not in {"RESERVED", "STAGED", "REJECTED"}:
                raise ValueError("invalid Arena slot state")

    async def readiness(self):
        if not self.formal:
            return self._admission_state("DISABLED")
        if not self.maintenance or self.maintenance.done() or not self.initial_reconciled:
            return self._admission_state("INITIALIZING", "SANDBOX_RECONCILIATION_PENDING")
        if self.admission_probe is None or self.admission_probe.done():
            self.admission_started = time.monotonic()
            self.admission_probe = asyncio.create_task(self._check_admission())
        probe = self.admission_probe
        remaining = self.admission_started + ADMISSION_TIMEOUT - time.monotonic()
        done, _ = await asyncio.wait({probe}, timeout=max(0, remaining))
        if not done or probe.cancelled():
            # 保持单个探针。即使数据库驱动清理连接尚未返回，准入也能及时关闭。
            if not probe.done() and not probe.cancelling():
                probe.cancel()
            return self._admission_state("DEPENDENCY_UNAVAILABLE", "SANDBOX_ADMISSION_CHECK_TIMEOUT")
        return self._admission_state(*probe.result())

    async def _check_admission(self):
        try:
            await self._dependencies()
            if await self.worker.health():
                return "READY", None
            return "NOT_READY", "SANDBOX_WORKER_NOT_READY"
        except (SandboxError, WorkerError) as exc:
            return "NOT_READY", str(exc)
        except (PersistenceError, SQLAlchemyError):
            return "DEPENDENCY_UNAVAILABLE", "SANDBOX_DATABASE_UNAVAILABLE"
        except TimeoutError:
            return "DEPENDENCY_UNAVAILABLE", "SANDBOX_ADMISSION_CHECK_TIMEOUT"

    async def _lock(self, session):
        await lock_run_scope(session, "sandbox-deployment:" + self.worker.deployment)
        return await session.scalar(select(func.clock_timestamp()))

    async def _authorized(self, session, principal, run_id):
        task = await session.get(WorkspaceAgentSubmissionRow, run_id)
        if (task is None or task.configuration.get("runtime_kind") != "NATIVE"
                or task.configuration.get("evaluation") is not None
                or task.tenant_id != principal.tenant_id or task.owner_user_id != principal.user_id):
            raise SandboxError("SANDBOX_TASK_NOT_FOUND")
        await WorkspaceService.require_write_access_in_session(session, principal, task.space_id)
        return task

    async def _task(self, session, principal, run_lease, invocation, now):
        task = await self._authorized(session, principal, run_lease.run_id)
        await lock_run_scope(session, task.run_id)
        control = await session.get(RunControlRow, task.run_id)
        root = await session.get(RuntimeRunExecutionRow, task.run_id)
        if (control is None or control.state != "ACTIVE" or control.cancel_command_id is not None
                or control.fencing_token != run_lease.fencing_token or control.owner_id != run_lease.owner_id
                or control.lease_until is None or control.lease_until <= now or root is None
                or root.status != "ACTIVE" or root.absolute_deadline is None or root.absolute_deadline <= now):
            raise SandboxError("SANDBOX_TASK_NOT_EXECUTABLE")
        invoke = await session.get(DurableToolInvocationRow, invocation)
        if (invoke is None or invoke.run_id != task.run_id or invoke.state != "STARTED"
                or invoke.owner_id != control.owner_id or invoke.fencing_token != control.fencing_token
                or invoke.tool_name not in {"execute_python", "execute_shell"}):
            raise SandboxError("SANDBOX_TOOL_ADMISSION_REQUIRED")
        return task, root, invoke

    async def _owner(self, session, run_id):
        return await session.scalar(select(Owner).where(Owner.deployment == self.worker.deployment, Owner.run_id == run_id))

    async def _live(self, session, owner):
        return await session.scalar(select(Lease).where(Lease.owner == owner, Lease.released_at.is_(None)))

    async def _active(self, session, sandbox):
        return await session.scalar(select(Execution).where(Execution.sandbox == sandbox, Execution.state.in_(ACTIVE)))

    async def _preflight(self):
        if self.formal:
            report = await self.readiness()
            if not report["ready"]:
                raise SandboxError(report["reason"])
        elif not await self.worker.health():
            raise SandboxError("SANDBOX_WORKER_UNAVAILABLE")

    async def acquire_or_get_sandbox(self, principal, run_lease, invocation):
        await self._preflight()
        async with self.database.transaction() as s:
            now = await self._lock(s)
            task, root, _ = await self._task(s, principal, run_lease, invocation, now)
            owner = await self._owner(s, task.run_id)
            if owner is None:
                total = await s.scalar(select(func.count()).select_from(Owner).where(Owner.deployment == self.worker.deployment))
                if total >= 4096:
                    raise SandboxError("SANDBOX_OWNER_CAPACITY")
                owner = Owner(id=uuid4(), deployment=self.worker.deployment, run_id=task.run_id,
                              kind="WORKSPACE_NATIVE_TASK", tenant_id=task.tenant_id, space_id=task.space_id,
                              user_id=task.owner_user_id, generation=0, fence=run_lease.fencing_token)
                s.add(owner)
                await s.flush()
            owner.fence = run_lease.fencing_token
            current = await self._live(s, owner.id)
            if current is None:
                current = await self._reserve(s, owner, invocation, root.absolute_deadline, now)
                if current is None:
                    return {"state": "QUEUED", "until": owner.queue_until}
            if current.state == "SAFE_IDLE":
                current.state = "READY"
                current.safe_idle_since = None
        if current.state in {"RECLAIMING", "EXECUTING"}:
            await self._fence(owner, current)
            return self._lease_view(current)
        return await self.provision(owner, current)

    async def _reserve(self, session, owner, invocation, deadline, now):
        in_use = (await session.execute(select(Lease, Owner).join(Owner, Owner.id == Lease.owner).where(
            Owner.deployment == self.worker.deployment, Lease.released_at.is_(None),
        ))).all()
        queued = (await session.scalars(select(Owner).join(
            RunControlRow, RunControlRow.run_id == Owner.run_id,
        ).join(RuntimeRunExecutionRow, RuntimeRunExecutionRow.run_id == Owner.run_id).where(
            Owner.deployment == self.worker.deployment, Owner.queue_until > now,
            RunControlRow.state == "ACTIVE", RunControlRow.lease_until > now,
            RunControlRow.cancel_command_id.is_(None), RuntimeRunExecutionRow.status == "ACTIVE",
            RuntimeRunExecutionRow.absolute_deadline > now,
        ).order_by(Owner.queued_at, Owner.id))).all()
        user = (owner.tenant_id, owner.user_id)
        used = sum((item.tenant_id, item.user_id) == user for _, item in in_use)
        eligible = next((item for item in queued if sum(
            (holder.tenant_id, holder.user_id) == (item.tenant_id, item.user_id) for _, holder in in_use
        ) < self.limits.user_slots), None)
        if owner.queue_key == invocation and owner.queue_until is not None and owner.queue_until <= now:
            raise SandboxError("SANDBOX_QUEUE_TIMEOUT")
        if len(in_use) >= self.limits.slots or used >= self.limits.user_slots or (eligible and eligible.id != owner.id):
            if owner.queue_until and owner.queue_until > now:
                if owner.queue_key != invocation:
                    raise SandboxError("SANDBOX_OWNER_ALREADY_QUEUED")
                return None
            if len(queued) >= self.limits.queue:
                raise SandboxError("SANDBOX_QUEUE_FULL")
            if sum((item.tenant_id, item.user_id) == user for item in queued) >= self.limits.user_queue:
                raise SandboxError("SANDBOX_USER_QUEUE_FULL")
            owner.queue_key, owner.queued_at = invocation, now
            owner.queue_until = min(deadline, now + timedelta(seconds=self.limits.wait_seconds))
            return None
        history = await session.scalar(select(func.count()).select_from(Lease).join(Owner, Owner.id == Lease.owner).where(
            Owner.deployment == self.worker.deployment,
        ))
        if history >= 4096:
            raise SandboxError("SANDBOX_LEASE_HISTORY_CAPACITY")
        owner.generation += 1
        owner.queue_key = owner.queued_at = owner.queue_until = None
        lease = Lease(id=uuid4(), owner=owner.id, generation=owner.generation, worker=self.worker.installation,
                      daemon=self.worker.daemon, create_intent=uuid4(), state="PROVISIONING",
                      restore_snapshot=owner.current_snapshot)
        session.add(lease)
        return lease

    def _identity(self, owner, lease, fact):
        in_provision = fact.get("status") in {"PROVISIONING", "RECONCILING"} and not fact.get("container_id")
        if (lease.worker != self.worker.installation or lease.daemon != self.worker.daemon
                or fact.get("sandbox_id") != str(lease.id) or fact.get("owner") != str(owner.id)
                or fact.get("generation") != lease.generation
                or (lease.container_id and fact.get("container_id") != lease.container_id and not in_provision)):
            raise SandboxError("SANDBOX_PHYSICAL_IDENTITY_MISMATCH")

    @staticmethod
    def _lease_view(lease):
        return {"state": lease.state, "sandbox_id": lease.id, "generation": lease.generation,
                "container_id": lease.container_id, "safe_idle_since": lease.safe_idle_since}

    async def _fence(self, owner, lease):
        if lease.worker != self.worker.installation or lease.daemon != self.worker.daemon:
            raise SandboxError("SANDBOX_PHYSICAL_IDENTITY_MISMATCH")
        if lease.fence_ack == owner.fence:
            return
        fact = await self.worker.request(owner, lease, "POST", "/fence")
        if fact.get("fence") != owner.fence:
            raise SandboxError("SANDBOX_FENCE_UNCONFIRMED")
        async with self.database.transaction() as s:
            await self._lock(s)
            current = await s.get(Owner, owner.id)
            row = await s.get(Lease, lease.id)
            if current.fence != owner.fence or current.generation != lease.generation or row.released_at:
                raise SandboxError("SANDBOX_FENCE_CHANGED")
            row.fence_ack = owner.fence
        lease.fence_ack = owner.fence

    async def _observation(self, owner, lease, fact, *, ready=False):
        self._identity(owner, lease, fact)
        async with self.database.transaction() as s:
            now = await self._lock(s)
            current = await s.get(Owner, owner.id)
            row = await s.get(Lease, lease.id)
            if current.fence != owner.fence or current.generation != row.generation or row.released_at:
                return self._lease_view(row)
            if row.container_id and fact.get("container_id") is None:
                return self._lease_view(row)
            if row.container_id and row.container_id != fact.get("container_id"):
                raise SandboxError("SANDBOX_PHYSICAL_IDENTITY_MISMATCH")
            row.container_id = fact.get("container_id") or row.container_id
            if (fact.get("status") == "RECLAIMED" and fact.get("observation") == "RELEASE_CONFIRMED"
                    and fact.get("resource_release_pending") is False):
                row.state, row.released_at = "RECLAIMED", now
                await s.execute(update(Snapshot).where(
                    Snapshot.sandbox == row.id, Snapshot.state.in_(STAGING),
                ).values(state="REJECTED"))
                active = await self._active(s, row.id)
                if active:
                    active.state = "UNKNOWN"
            elif ready and row.state in {"PROVISIONING", "READY"}:
                row.state = "READY"
            return self._lease_view(row)

    async def provision(self, owner, lease, *, fact=None):
        await self._fence(owner, lease)
        if lease.state not in {"PROVISIONING", "READY"}:
            return self._lease_view(lease)
        if lease.state == "PROVISIONING" and fact is None:
            if self.formal and not (await self.readiness())["ready"]:
                return self._lease_view(lease)
            if not await self._provision_guard(owner, lease):
                async with self.database.session() as s:
                    return self._lease_view(await s.get(Lease, lease.id))
            fact = await self.worker.request(owner, lease, "PUT", operation=lease.create_intent,
                                             raw=wire({"storage": "checkpointed"}))
        elif fact is None:
            fact = await self.worker.request(owner, lease, "GET")
        self._identity(owner, lease, fact)
        ready = fact.get("status") == "READY" and fact.get("observation") == "RUNNING"
        if ready:
            content = None
            expected_digest = None
            async with self.database.session() as s:
                task = await s.get(WorkspaceAgentSubmissionRow, owner.run_id)
                initial_files = (task.configuration.get("sandbox_files") or {}) if task else {}
                snapshot = await s.get(Snapshot, lease.restore_snapshot) if lease.restore_snapshot else None
            if lease.restore_snapshot:
                if snapshot is None or snapshot.owner != owner.id or snapshot.state != "PUBLISHED":
                    raise SandboxError("SANDBOX_RESTORE_VERSION_INVALID")
                expected_digest = snapshot.manifest_digest
                if fact.get("restored_digest") != expected_digest:
                    content = await self._read_snapshot(snapshot)
            elif initial_files:
                seed = pack({f"inputs/{name}": value.encode("utf-8") for name, value in initial_files.items()})
                expected_digest = hashlib.sha256(seed).hexdigest()
                if fact.get("restored_digest") != expected_digest:
                    content = seed
            if content is not None:
                fact = await self.worker.request(owner, lease, "PUT", "/workspace", raw=content,
                                                 operation=uuid5(NAMESPACE_URL, f"{lease.id}:restore"))
                ready = fact.get("status") == "READY" and fact.get("restored_digest") == expected_digest
        return await self._observation(owner, lease, fact, ready=ready)

    async def submit_execution(self, principal, run_lease, invocation, payload: ExecutionInput, *, budget_seconds=None):
        args = payload.model_dump(exclude={"language", "deadline_epoch_ms"})
        args_digest = canonical_json_digest(args)
        if self.formal:
            report = await self.readiness()
            if not report["ready"] and (report["state"] in {"INITIALIZING", "DEPENDENCY_UNAVAILABLE"}
                                       or report["reason"] == "SANDBOX_DATABASE_SCHEMA_MISMATCH"):
                raise SandboxError(report["reason"])
            async with self.database.session() as s:
                await self._authorized(s, principal, run_lease.run_id)
                prior = await s.scalar(select(Execution).join(Owner, Owner.id == Execution.owner).where(
                    Execution.invocation == invocation, Owner.deployment == self.worker.deployment,
                    Owner.run_id == run_lease.run_id,
                ))
                if prior:
                    invoke = await s.get(DurableToolInvocationRow, invocation)
                    if (prior.args_digest != args_digest or invoke is None
                            or invoke.tool_name != "execute_" + payload.language):
                        raise SandboxError("SANDBOX_INVOCATION_DIGEST")
                    return self._execution_view(prior)
            if not report["ready"]:
                raise SandboxError(report["reason"])
        else:
            await self._preflight()
        async with self.database.transaction() as s:
            now = await self._lock(s)
            task, runtime, invoke = await self._task(s, principal, run_lease, invocation, now)
            if args_digest != invoke.arguments_digest or invoke.tool_name != "execute_" + payload.language:
                raise SandboxError("SANDBOX_INVOCATION_DIGEST")
            owner = await self._owner(s, task.run_id)
            if owner is None or owner.fence != run_lease.fencing_token:
                raise SandboxError("SANDBOX_NOT_ACQUIRED")
            prior = await s.scalar(select(Execution).where(Execution.invocation == invocation))
            if prior:
                if prior.args_digest != args_digest:
                    raise SandboxError("SANDBOX_INVOCATION_DIGEST")
                return self._execution_view(prior)
            lease = await self._live(s, owner.id)
            if (lease is None or lease.state != "READY" or lease.fence_ack != owner.fence
                    or await self._active(s, lease.id)):
                raise SandboxError("SANDBOX_NOT_READY")
            total = await s.scalar(select(func.count()).select_from(Execution).join(Owner, Owner.id == Execution.owner)
                                   .where(Owner.deployment == self.worker.deployment))
            if total >= 4096:
                raise SandboxError("SANDBOX_EXECUTION_HISTORY_CAPACITY")
            limit = int((runtime.absolute_deadline - now).total_seconds() * 1000)
            if budget_seconds is not None:
                limit = min(limit, int(budget_seconds() * 1000))
            if limit < 100:
                raise SandboxError("SANDBOX_DEADLINE_EXPIRED")
            timeout = min(payload.timeout_ms, limit)
            stop_at = now + timedelta(milliseconds=timeout)
            content = wire({**payload.model_dump(), "timeout_ms": timeout, "deadline_epoch_ms": int(stop_at.timestamp()*1000)})
            execution = Execution(id=uuid4(), sandbox=lease.id, owner=owner.id, invocation=invocation,
                                  operation=uuid4(), fence=owner.fence, args_digest=args_digest,
                                  wire_digest=hashlib.sha256(content).hexdigest(), deadline=stop_at,
                                  state="RESERVED")
            s.add(execution)
            if self.formal:
                await s.flush()
                await self._allocate_snapshot(s, owner, lease, execution)
            lease.state, lease.safe_idle_since = "EXECUTING", None
        if self.formal:
            try:
                await self._preflight()
                async with self.database.transaction() as s:
                    now = await self._lock(s)
                    await self._task(s, principal, run_lease, invocation, now)
                    actual = await s.get(Execution, execution.id)
                    current = await s.get(Owner, owner.id)
                    if (actual.state not in {"RESERVED", "INDETERMINATE"} or actual.cancel_intent
                            or actual.deadline <= now or (current.fence, current.generation) != (owner.fence, lease.generation)):
                        raise SandboxError("SANDBOX_ADMISSION_REVOKED")
            except (SandboxError, PersistenceError, SQLAlchemyError):
                return await self._not_dispatched(execution)
        # 已越过边界时即使响应丢失，也只查询原 Execution；不制造替代派发。
        try:
            response = await self.worker.request(owner, lease, "PUT", f"/executions/{execution.id}",
                                                 operation=execution.operation, raw=content)
            await self._record_execution(owner, lease, execution, response)
        except WorkerError as exc:
            if self.formal and str(exc) == "WORKER_ADMISSION_CLOSED":
                return await self._not_dispatched(execution)
            await self._mark_execution_uncertain(execution.id)
        async with self.database.session() as s:
            return self._execution_view(await s.get(Execution, execution.id))

    async def _not_dispatched(self, execution):
        async with self.database.transaction() as s:
            await self._lock(s)
            row = await s.get(Execution, execution.id)
            if row.state in {"RESERVED", "INDETERMINATE"}:
                row.state, row.safe_error = "NOT_STARTED", "SANDBOX_ADMISSION_REVOKED"
                await self._reject_reservation(s, row.id)
                current = await s.get(Lease, execution.sandbox)
                if current.state == "EXECUTING":
                    current.state = "READY"
            return self._execution_view(row)

    @staticmethod
    def _execution_view(execution):
        return {"state": execution.state, "execution_id": execution.id, "sandbox_id": execution.sandbox,
                "receipt": execution.receipt, "error": execution.safe_error,
                "cancel_requested": execution.cancel_intent is not None}

    async def _mark_execution_uncertain(self, eid):
        async with self.database.transaction() as s:
            await self._lock(s)
            row = await s.get(Execution, eid)
            if row.state in {"RESERVED", "SUBMITTED", "INDETERMINATE"}:
                row.state, row.safe_error = "INDETERMINATE", "WORKER_RESPONSE_UNKNOWN"

    async def _record_execution(self, owner, lease, execution, fact):
        if (fact.get("execution_id") != str(execution.id) or fact.get("operation_id") != str(execution.operation)
                or fact.get("sandbox_id") != str(lease.id) or fact.get("generation") != lease.generation):
            raise SandboxError("SANDBOX_EXECUTION_IDENTITY_MISMATCH")
        async with self.database.transaction() as s:
            await self._lock(s)
            current = await s.get(Owner, owner.id)
            row = await s.get(Execution, execution.id)
            if current.fence != owner.fence or current.generation != lease.generation or row.state not in ACTIVE:
                return self._execution_view(row)
            if current.fence != row.fence and fact.get("status") not in {"CANCELLED", "TIMED_OUT", "NOT_STARTED", "UNKNOWN", "FAILED"}:
                return self._execution_view(row)
            if row.state == "PUBLISHING":
                return self._execution_view(row)
            status = fact.get("status")
            row.receipt = {k: fact.get(k) for k in (
                "duration_ms", "exit_code", "termination_confirmed", "resource_release_pending", "workspace",
                "quiesce_ms", "export_ms", "launch_ms", "start_ms",
            )}
            if self.formal:
                for key in ("stdout", "stderr"):
                    value = fact.get(key, "")
                    row.receipt[key] = value.encode("utf-8")[:1024].decode("utf-8", "ignore") if isinstance(value, str) else ""
                row.receipt["truncated"] = bool(fact.get("truncated") or any(
                    isinstance(fact.get(key), str) and row.receipt[key] != fact[key] for key in ("stdout", "stderr")
                ))
            if status == "QUIESCING" and fact.get("termination_confirmed") is True:
                row.state, row.safe_error = "QUIESCING", None
            elif status in {"CANCELLED", "TIMED_OUT", "NOT_STARTED", "FAILED", "UNKNOWN"} and (
                fact.get("termination_confirmed") is True and fact.get("resource_release_pending") is False
            ):
                row.state, row.safe_error = status, fact.get("error")
                await self._reject_reservation(s, row.id)
            elif status in {"ACCEPTED", "RUNNING", "CANCEL_PENDING", "STOP_PENDING"}:
                if row.state != "QUIESCING":
                    row.state, row.safe_error = "SUBMITTED", None
            return self._execution_view(row)

    async def _owned_execution(self, principal, eid):
        async with self.database.transaction() as s:
            row = await s.get(Execution, eid)
            if row is None:
                raise SandboxError("SANDBOX_EXECUTION_NOT_FOUND")
            owner = await s.get(Owner, row.owner)
            if owner.deployment != self.worker.deployment:
                raise SandboxError("SANDBOX_EXECUTION_NOT_FOUND")
            await self._authorized(s, principal, owner.run_id)
            return owner, await s.get(Lease, row.sandbox), row

    async def query_execution(self, principal, eid):
        owner, lease, row = await self._owned_execution(principal, eid)
        if row.state in ACTIVE and row.state != "PUBLISHING":
            await self._query(owner, lease, row)
        async with self.database.session() as s:
            return self._execution_view(await s.get(Execution, eid))

    async def _query(self, owner, lease, row):
        try:
            fact = await self.worker.request(owner, lease, "GET", f"/executions/{row.id}")
            return await self._record_execution(owner, lease, row, fact)
        except WorkerError as exc:
            # 派发前的持久预约也可被查询。当前 404 不能证明后续不会接到原 PUT。
            if self.formal and row.state == "RESERVED" and exc.status == 404 and row.deadline.timestamp() > time.time():
                return self._execution_view(row)
            await self._mark_execution_uncertain(row.id)

    async def cancel_execution(self, principal, eid):
        owner, lease, row = await self._owned_execution(principal, eid)
        await self._cancel(owner, lease, row)
        return await self.query_execution(principal, eid)

    async def _cancel(self, owner, lease, execution):
        async with self.database.transaction() as s:
            await self._lock(s)
            current = await s.get(Owner, owner.id)
            row = await s.get(Execution, execution.id)
            if current.fence != owner.fence or row.state not in ACTIVE or row.state == "PUBLISHING":
                return
            row.cancel_intent = row.cancel_intent or uuid5(NAMESPACE_URL, f"{row.id}:cancel")
        await self._fence(owner, lease)
        await self.worker.request(owner, lease, "POST", f"/executions/{row.id}/cancel", operation=row.cancel_intent)

    async def get_resource_usage(self, principal, run_id):
        async with self.database.transaction() as s:
            await self._authorized(s, principal, run_id)
            owner = await self._owner(s, run_id)
            lease = await self._live(s, owner.id) if owner else None
        if lease is None:
            return {"measurement": "UNAVAILABLE"}
        return await self.worker.request(owner, lease, "GET", "/usage")

    async def _read_snapshot(self, snapshot):
        if snapshot.store != self.store.id:
            raise SandboxError("SANDBOX_SNAPSHOT_STORE_MISMATCH")
        try:
            return await asyncio.to_thread(self.store.read, snapshot.slot, snapshot.wire_bytes, snapshot.manifest_digest)
        except (ValueError, OSError):
            raise SandboxError("SANDBOX_SNAPSHOT_UNAVAILABLE") from None

    async def read_workspace(self, principal, run_id):
        async with self.database.transaction() as s:
            await self._authorized(s, principal, run_id)
            owner = await self._owner(s, run_id)
            snapshot = await s.get(Snapshot, owner.current_snapshot) if owner and owner.current_snapshot else None
            if snapshot is None or snapshot.state != "PUBLISHED" or snapshot.owner != owner.id:
                raise SandboxError("SANDBOX_SNAPSHOT_NOT_FOUND")
        return await self._read_snapshot(snapshot)

    async def commit_workspace(self, principal, eid):
        owner, lease, execution = await self._owned_execution(principal, eid)
        if execution.state == "SUCCEEDED":
            return self._execution_view(execution)
        if execution.state == "PUBLISHING":
            return await self._acknowledge(owner, lease, execution)
        if execution.state != "QUIESCING" or execution.fence != owner.fence:
            raise SandboxError("SANDBOX_WORKSPACE_NOT_QUIESCENT")
        raw = await self.worker.request(owner, lease, "GET", f"/executions/{eid}/workspace", binary=True)
        try:
            files, manifest = validate(raw)
            async with self.database.session() as s:
                task = await s.get(WorkspaceAgentSubmissionRow, owner.run_id)
            if task and task.configuration.get("sandbox"):
                from .artifacts import artifact_files
                artifact_files(files)
        except WorkspaceInvalid:
            raise SandboxError("SANDBOX_WORKSPACE_INVALID") from None
        if (execution.receipt or {}).get("workspace") != manifest:
            raise SandboxError("SANDBOX_WORKSPACE_DIGEST_MISMATCH")
        snapshot = await self._stage(owner, lease, execution, raw, manifest)
        if snapshot.state not in {"VALIDATED", "PUBLISHED"}:
            try:
                await asyncio.to_thread(self.store.write, snapshot.slot, raw, manifest["digest"])
            except (ValueError, OSError):
                raise SandboxError("SANDBOX_SNAPSHOT_WRITE_FAILED") from None
            async with self.database.transaction() as s:
                await self._lock(s)
                row = await s.get(Snapshot, snapshot.id)
                if row.state == "STAGED":
                    row.state = "VALIDATED"
        await self._publish(principal, owner, lease, execution, snapshot.id)
        return await self._acknowledge(owner, lease, execution)

    async def _stage(self, owner, lease, execution, raw, manifest):
        async with self.database.transaction() as s:
            await self._lock(s)
            current = await s.get(Owner, owner.id)
            row = await s.get(Execution, execution.id)
            if (current.fence != execution.fence or current.generation != lease.generation or row.cancel_intent
                    or row.state not in {"QUIESCING", "PUBLISHING", "SUCCEEDED"}):
                raise SandboxError("SANDBOX_STALE_SNAPSHOT")
            prior = await s.scalar(select(Snapshot).where(Snapshot.execution == execution.id))
            if prior:
                if prior.state == "RESERVED" and self.formal:
                    if prior.store != self.store.id or prior.parent != current.current_snapshot:
                        raise SandboxError("SANDBOX_STALE_SNAPSHOT")
                    try:
                        await self._bind_store(s)
                    except (OSError, ValueError):
                        raise SandboxError("SANDBOX_ARENA_UNAVAILABLE") from None
                    prior.wire_bytes, prior.manifest_digest = len(raw), manifest["digest"]
                    prior.files, prior.bytes, prior.state = manifest["files"], manifest["bytes"], "STAGED"
                    return prior
                if prior.manifest_digest != manifest["digest"] or prior.state == "REJECTED":
                    raise SandboxError("SANDBOX_SNAPSHOT_CONFLICT")
                return prior
            if self.formal:
                raise SandboxError("SANDBOX_SNAPSHOT_RESERVATION_MISSING")
            return await self._allocate_snapshot(s, current, lease, execution, raw, manifest)

    async def _reject_reservation(self, session, eid):
        await session.execute(update(Snapshot).where(Snapshot.execution == eid, Snapshot.state == "RESERVED")
                              .values(state="REJECTED"))

    async def _allocate_snapshot(self, s, owner, lease, execution, raw=None, manifest=None):
        await lock_run_scope(s, f"sandbox-arena:{self.store.id}")
        try:
            await self._bind_store(s)
        except (OSError, ValueError):
            raise SandboxError("SANDBOX_ARENA_UNAVAILABLE") from None
        count = await s.scalar(select(func.count()).select_from(Snapshot).where(Snapshot.owner == owner.id))
        if count >= self.limits.owner_snapshots:
            raise SandboxError("SANDBOX_OWNER_SNAPSHOT_CAPACITY")
        stages = await s.scalar(select(func.count()).select_from(Snapshot).where(
            Snapshot.store == self.store.id, Snapshot.state.in_(STAGING),
        ))
        if stages >= self.limits.staging:
            raise SandboxError("SANDBOX_STAGING_CAPACITY")
        largest = await s.scalar(select(func.max(Snapshot.slot)).where(Snapshot.store == self.store.id))
        slot = 0 if largest is None else largest + 1
        if slot >= self.store.slots:
            raise SandboxError("SANDBOX_SNAPSHOT_CAPACITY")
        parent = await s.get(Snapshot, owner.current_snapshot) if owner.current_snapshot else None
        metadata = manifest or {"files": 0, "bytes": 0, "digest": "0" * 64}
        snapshot = Snapshot(id=uuid4(), owner=owner.id, sandbox=lease.id, execution=execution.id,
                            generation=lease.generation, operation=execution.operation, fence=execution.fence,
                            parent=owner.current_snapshot, version=parent.version + 1 if parent else 1,
                            store=self.store.id, slot=slot, wire_bytes=len(raw or b""), manifest_digest=metadata["digest"],
                            files=metadata["files"], bytes=metadata["bytes"], state="STAGED" if raw else "RESERVED")
        s.add(snapshot)
        return snapshot

    async def _publish(self, principal, owner, lease, execution, snapshot_id):
        rejected = False
        async with self.database.transaction() as s:
            now = await self._lock(s)
            await self._authorized(s, principal, owner.run_id)
            await lock_run_scope(s, owner.run_id)
            current = await s.get(Owner, owner.id)
            control = await s.get(RunControlRow, owner.run_id)
            run = await s.get(RuntimeRunExecutionRow, owner.run_id)
            snapshot = await s.get(Snapshot, snapshot_id)
            row = await s.get(Execution, execution.id)
            physical = await s.get(Lease, lease.id)
            if snapshot.state == "PUBLISHED" and current.current_snapshot == snapshot.id:
                return
            if (snapshot.state != "VALIDATED" or current.current_snapshot != snapshot.parent
                    or current.generation != lease.generation or current.fence != execution.fence
                    or row.state != "QUIESCING" or row.cancel_intent or physical.state != "EXECUTING"
                    or control is None or control.state != "ACTIVE" or control.fencing_token != execution.fence
                    or control.cancel_command_id or not control.lease_until or control.lease_until <= now
                    or run is None or run.status != "ACTIVE" or not run.absolute_deadline or run.absolute_deadline <= now):
                if snapshot.state in {"VALIDATED", "STAGED"}:
                    snapshot.state = "REJECTED"
                rejected = True
            else:
                current.current_snapshot, snapshot.state, snapshot.published_at = snapshot.id, "PUBLISHED", now
                row.state = "PUBLISHING"
        if rejected:
            raise SandboxError("SANDBOX_STALE_SNAPSHOT")

    async def _acknowledge(self, owner, lease, execution):
        async with self.database.session() as s:
            snapshot = await s.scalar(select(Snapshot).where(Snapshot.execution == execution.id))
            current = await s.get(Owner, owner.id)
            if (snapshot is None or snapshot.state != "PUBLISHED" or current.current_snapshot != snapshot.id
                    or owner.fence != current.fence or current.generation != lease.generation):
                raise SandboxError("SANDBOX_STALE_SNAPSHOT")
        if owner.fence == execution.fence:
            result = await self.worker.request(
                owner, lease, "POST", f"/executions/{execution.id}/commit",
                operation=uuid5(NAMESPACE_URL, f"{execution.id}:publish"), raw=wire({"digest": snapshot.manifest_digest}),
            )
        else:
            # 高 Fence 只读原来已经提交的回执，不以新身份补发旧写入。
            result = await self.worker.request(owner, lease, "GET", f"/executions/{execution.id}")
        if (result.get("status") != "SUCCEEDED" or result.get("execution_id") != str(execution.id)
                or result.get("operation_id") != str(execution.operation) or result.get("sandbox_id") != str(lease.id)
                or result.get("generation") != lease.generation or result.get("termination_confirmed") is not True
                or (result.get("workspace") or {}).get("digest") != snapshot.manifest_digest):
            raise SandboxError("SANDBOX_COMMIT_UNCONFIRMED")
        async with self.database.transaction() as s:
            await self._lock(s)
            current = await s.get(Owner, owner.id)
            physical = await s.get(Lease, lease.id)
            row = await s.get(Execution, execution.id)
            if (current.fence == owner.fence and current.current_snapshot == snapshot.id
                    and not physical.released_at and physical.state == "EXECUTING" and row.state == "PUBLISHING"):
                row.state, row.safe_error = "SUCCEEDED", None
                physical.state = "READY"
            return self._execution_view(row)

    async def _business_idle(self, s, owner):
        run = await s.get(RuntimeRunExecutionRow, owner.run_id)
        control = await s.get(RunControlRow, owner.run_id)
        if run is None or control is None:
            return False
        if control.state == "CLOSED" and run.status in TERMINAL_RUN:
            return True
        waiting_step = await s.scalar(select(DurableApprovalRow.step_id).join(
            RuntimeStepExecutionRow, (RuntimeStepExecutionRow.run_id == DurableApprovalRow.run_id)
            & (RuntimeStepExecutionRow.step_id == DurableApprovalRow.step_id),
        ).where(
            DurableApprovalRow.run_id == owner.run_id, DurableApprovalRow.state == "PENDING",
            RuntimeStepExecutionRow.status.in_(("PENDING", "RUNNING")),
        ).limit(1))
        if waiting_step is None:
            return False
        other_step = await s.scalar(select(RuntimeStepExecutionRow.step_id).where(
            RuntimeStepExecutionRow.run_id == owner.run_id, RuntimeStepExecutionRow.status == "RUNNING",
            RuntimeStepExecutionRow.step_id != waiting_step,
        ).limit(1))
        model = await s.scalar(select(RuntimeModelInvocationRow.run_id).where(
            RuntimeModelInvocationRow.run_id == owner.run_id, RuntimeModelInvocationRow.state == "STARTED",
        ).limit(1))
        executing = await s.scalar(select(DurableToolInvocationRow.invocation_id).where(
            DurableToolInvocationRow.run_id == owner.run_id, DurableToolInvocationRow.state.in_(("STARTED", "UNKNOWN")),
        ).limit(1))
        return control.state == "ACTIVE" and run.status == "ACTIVE" and not any((other_step, model, executing))

    async def mark_safe_idle(self, owner, lease, fact):
        self._identity(owner, lease, fact)
        if fact.get("status") != "READY" or fact.get("observation") != "RUNNING":
            return False
        async with self.database.transaction() as s:
            now = await self._lock(s)
            await lock_run_scope(s, owner.run_id)
            current = await s.get(Owner, owner.id)
            row = await s.get(Lease, lease.id)
            if (current.fence != owner.fence or current.generation != lease.generation
                    or row.released_at or row.state not in {"READY", "SAFE_IDLE"} or await self._active(s, lease.id)):
                return False
            if not await self._business_idle(s, current):
                row.state, row.safe_idle_since = "READY", None
                return False
            row.state, row.safe_idle_since = "SAFE_IDLE", row.safe_idle_since or now
            return True

    async def reclaim_sandbox(self, owner, lease):
        async with self.database.transaction() as s:
            now = await self._lock(s)
            await lock_run_scope(s, owner.run_id)
            current = await s.get(Owner, owner.id)
            row = await s.get(Lease, lease.id)
            if current.fence != owner.fence or current.generation != row.generation or row.released_at:
                return False
            if row.state != "RECLAIMING":
                if (row.state != "SAFE_IDLE" or row.safe_idle_since is None
                        or row.safe_idle_since + timedelta(seconds=self.limits.idle_seconds) > now
                        or await self._active(s, row.id) or not await self._business_idle(s, current)):
                    return False
                row.state = "RECLAIMING"
        await self._fence(owner, lease)
        fact = await self.worker.request(owner, lease, "POST", "/reclaim",
                                         operation=uuid5(NAMESPACE_URL, f"{lease.id}:reclaim"))
        return (await self._observation(owner, lease, fact))["state"] == "RECLAIMED"

    async def _provision_guard(self, owner, lease):
        async with self.database.transaction() as s:
            now = await self._lock(s)
            access = await SpaceRepository.lock_space(s, owner.space_id, owner.tenant_id)
            user = await s.get(UserRow, owner.user_id)
            visible = await s.execute(SpaceRepository.visible_to(owner.tenant_id, owner.user_id).where(
                SpaceRow.id == owner.space_id,
            ))
            approved = (access and visible.one_or_none() is not None and user is not None
                        and user.tenant_id == owner.tenant_id and user.principal_kind == "HUMAN"
                        and user.disabled_at is None)
            await lock_run_scope(s, owner.run_id)
            current = await s.get(Owner, owner.id)
            control = await s.get(RunControlRow, owner.run_id)
            run = await s.get(RuntimeRunExecutionRow, owner.run_id)
            row = await s.get(Lease, lease.id)
            if (not approved or current.fence != owner.fence or current.generation != lease.generation or row.state != "PROVISIONING"
                    or control is None or control.fencing_token != owner.fence or control.state != "ACTIVE"
                    or not control.lease_until or control.lease_until <= now or control.cancel_command_id
                    or run is None or run.status != "ACTIVE" or not run.absolute_deadline or run.absolute_deadline <= now):
                if not row.create_requested and row.state == "PROVISIONING" and current.generation == row.generation:
                    row.state, row.released_at = "RECLAIMED", now
                return False
            row.create_requested = True
            return True

    async def reconcile_owner(self, owner, lease):
        if lease.state == "RECLAIMING":
            return await self.reclaim_sandbox(owner, lease)
        await self._fence(owner, lease)
        try:
            fact = await self.worker.request(owner, lease, "GET")
        except WorkerError as exc:
            if exc.status == 404 and lease.state == "PROVISIONING":
                return await self.provision(owner, lease)
            raise
        self._identity(owner, lease, fact)
        if fact.get("status") == "RECLAIMED":
            async with self.database.session() as s:
                active = await self._active(s, lease.id)
            if self.formal and active and active.state == "PUBLISHING":
                try:
                    await self._acknowledge(owner, lease, active)
                except SandboxError as exc:
                    if str(exc) != "SANDBOX_COMMIT_UNCONFIRMED":
                        raise
            elif active:
                await self._query(owner, lease, active)
            return await self._observation(owner, lease, fact)
        if lease.state == "PROVISIONING":
            return await self.provision(owner, lease, fact=fact)
        async with self.database.session() as s:
            row = await self._active(s, lease.id)
            control = await s.get(RunControlRow, owner.run_id)
        if row:
            if row.state != "PUBLISHING" and (row.cancel_intent or row.fence != owner.fence
                                               or (control and (control.cancel_command_id
                                                                or control.state == "CLOSED"))):
                await self._cancel(owner, lease, row)
            elif row.state == "PUBLISHING":
                return await self._acknowledge(owner, lease, row)
            await self._query(owner, lease, row)
            return None
        if await self.mark_safe_idle(owner, lease, fact):
            return await self.reclaim_sandbox(owner, lease)
        return None

    async def reconcile_once(self):
        # 验证原安装身份；不可达时不修改或归还原 Slot。
        await self.worker.health()
        async with self.database.transaction() as s:
            now = await self._lock(s)
            query = select(Owner, Lease).join(Lease, Lease.owner == Owner.id).where(
                Owner.deployment == self.worker.deployment, Lease.released_at.is_(None),
            )
            if not self.formal or self.initial_reconciled:
                query = query.where(Lease.reconcile_at.is_(None) | (Lease.reconcile_at <= now))
            if not self.formal:
                query = query.where(Lease.reconcile_count < 8)
            rows = (await s.execute(query.limit(4))).all()
            for owner, lease in rows:
                await lock_run_scope(s, owner.run_id)
                control = await s.get(RunControlRow, owner.run_id)
                if control and control.fencing_token > owner.fence:
                    owner.fence = control.fencing_token
                lease.reconcile_at = now + timedelta(seconds=2)
        await asyncio.gather(*(self._reconcile(owner, lease) for owner, lease in rows))
        self.initial_reconciled = True

    async def _reconcile(self, owner, lease):
        failure = None
        try:
            await self.reconcile_owner(owner, lease)
        except (WorkerError, SandboxError) as exc:
            failure = str(exc)[:64]
        async with self.database.transaction() as s:
            now = await self._lock(s)
            row = await s.get(Lease, lease.id)
            if not row.released_at:
                row.safe_error = failure
                row.reconcile_count = row.reconcile_count + 1 if failure else 0
                if failure:
                    row.reconcile_at = now + timedelta(seconds=min(60, 2**min(6, row.reconcile_count)))
                    if row.reconcile_count == 8:
                        LOG.warning("Sandbox %s requires reconciliation", lease.id)

    async def _maintenance(self):
        while True:
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                LOG.debug("Sandbox reconciliation dependency cancelled its operation")
            except (WorkerError, SandboxError, PersistenceError, SQLAlchemyError, TimeoutError, OSError) as exc:
                LOG.debug("Sandbox reconciliation dependency unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(1)

    def start(self):
        self.maintenance = asyncio.create_task(self._maintenance())

    async def close(self):
        if self.maintenance:
            self.maintenance.cancel()
            await asyncio.gather(self.maintenance, return_exceptions=True)
        if self.admission_probe and not self.admission_probe.done():
            self.admission_probe.cancel()
            await asyncio.wait({self.admission_probe}, timeout=2)
        self._admission_state("DISABLED")
        await self.worker.close()
