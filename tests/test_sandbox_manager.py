"""真实 PostgreSQL 上的准入、发布和对账。Worker 故障由协议替身注入。"""

import asyncio
from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from core.persistence.models import WorkspaceAgentSubmissionRow
from core.persistence.repositories.execution import DurableExecutionRepository
from core.persistence.repositories.memory_lifecycle import MemoryLifecycleRepository
from core.runtime.event_journal_store import PostgresRunEventJournal
from core.runtime.events import RunCompletedPayload, RuntimeEvent, RuntimeEventType
from core.runtime.execution_aggregate import ExecutionRootInput
from core.runtime.planning import TaskCapabilityRequirements, create_single_step_plan
from core.runtime.run_control import DurableRunControlService
from core.runtime.tool_contract import ToolInvocation
from core.runtime.tool_idempotency import DurableToolInvocationService
from core.sandbox.client import WorkerError
from core.sandbox.manager import Limits, SandboxError, SandboxManager
from core.sandbox.models import SandboxLeaseRow, SandboxOwnerRow, SandboxSnapshotRow
from core.sandbox.store import SnapshotStore
from core.sandbox.worker.contracts import ExecutionInput
from core.sandbox.worker.workspace_bundle import pack, validate
from core.workspace.service import WorkspaceService
from tests.test_stage6_wp2_ownership import _create_user, _principal


async def new_principal(db, tenant="sandbox-test"):
    return _principal(await _create_user(db, ("USER",), tenant_id=tenant), "USER", tenant_id=tenant)


async def seed_run(db, principal):
    space = (await WorkspaceService(db).create_team(principal, "Sandbox fixture")).space
    run = str(uuid4())
    control = DurableRunControlService(db, lease_seconds=120)
    lease = await control.claim(run, "sandbox-harness")
    await MemoryLifecycleRepository(db).bind_run(lease, None, [], [])
    repo = DurableExecutionRepository(db, control)
    await repo.initialize(ExecutionRootInput(
        run, {"resolved_agent_id": "core_router"}, create_single_step_plan("core_router", TaskCapabilityRequirements()),
        datetime.now(UTC) + timedelta(minutes=2), {"max_tool_calls":12}, {}, {},
    ), lease=lease)
    async with db.transaction() as session:
        session.add(WorkspaceAgentSubmissionRow(
            run_id=run, request_id=uuid4(), space_id=space.id, owner_user_id=principal.user_id,
            tenant_id=principal.tenant_id, configuration={"runtime_kind":"NATIVE"}, request_digest="b"*64,
        ))
    return lease


async def invocation(db, lease, code="print('fixture')", *, language="python", timeout=6000):
    obj = ToolInvocation.create(tool_name="execute_"+language, arguments={"script":code, "timeout_ms":timeout})
    service = DurableToolInvocationService(db)
    await service.prepare(lease=lease, step_id="fixture", invocation=obj, tool_name=obj.tool_name)
    await service.start(lease=lease, invocation_id=obj.invocation_id)
    return obj.invocation_id, ExecutionInput(language=language, script=code, timeout_ms=timeout)


async def close_run(db, lease):
    repo = DurableExecutionRepository(db, DurableRunControlService(db))
    event = RuntimeEvent(
        schema_version=RuntimeEvent.CURRENT_SCHEMA_VERSION, event_id=str(uuid4()), run_id=lease.run_id,
        trace_id=lease.run_id, sequence=1, event_type=RuntimeEventType.RUN_COMPLETED,
        emitted_at=datetime.now(UTC), component="sandbox_harness",
        payload=RunCompletedPayload(status="SUCCEEDED", stop_reason="COMPLETED"),
    )
    await repo.finalize_terminal(lease, event=event, journal=PostgresRunEventJournal(db))


class ProtocolWorker:
    def __init__(self):
        self.deployment, self.installation, self.daemon = "lab", uuid4(), "test-daemon"
        self.boxes, self.executions, self.fences = {}, {}, {}
        self.creates, self.launches = 0, 0
        self.lost = None
        self.contents = pack({"a.txt": b"captured"})

    async def health(self):
        return True

    async def request(self, owner, lease, method, suffix="", *, operation=None, raw=b"", binary=False):
        if suffix == "/fence":
            self.fences[owner.id] = max(self.fences.get(owner.id, 0), owner.fence)
            return {"fence":owner.fence}
        assert owner.fence >= self.fences[owner.id]
        if not suffix and method == "PUT" and lease.id not in self.boxes:
            self.creates += 1
            self.boxes[lease.id] = dict(
                sandbox_id=str(lease.id), owner=str(owner.id), generation=lease.generation, status="READY",
                observation="RUNNING", resource_release_pending=True, container_id=f"{self.creates:064x}",
            )
            if self.lost == "create":
                self.lost = None
                raise WorkerError("WORKER_UNAVAILABLE")
        if lease.id not in self.boxes:
            raise WorkerError("WORKER_REQUEST_REJECTED",404)
        if suffix == "/reclaim":
            self.boxes[lease.id].update(status="RECLAIMED", observation="RELEASE_CONFIRMED",
                                         resource_release_pending=False)
            if self.lost == "reclaim":
                self.lost = None
                raise WorkerError("WORKER_UNAVAILABLE")
        if suffix == "/workspace":
            self.boxes[lease.id]["restored_digest"] = validate(raw)[1]["digest"]
        if not suffix or suffix in ("/reclaim","/workspace"):
            return dict(self.boxes[lease.id])
        _, _, eid, *action = suffix.split("/")
        if method == "PUT":
            self.launches += 1
            self.executions[eid] = {
                "sandbox_id": str(lease.id), "execution_id": eid, "generation": lease.generation,
                "operation_id": str(operation), "status": "QUIESCING", "termination_confirmed": True,
                "resource_release_pending":True, "workspace":validate(self.contents)[1],
            }
            if self.lost == "execute":
                self.lost = None
                raise WorkerError("WORKER_UNAVAILABLE")
        if action == ["workspace"]:
            return self.contents
        if action == ["commit"]:
            assert json.loads(raw)["digest"] == self.executions[eid]["workspace"]["digest"]
            self.executions[eid]["status"] = "SUCCEEDED"
            if self.lost == "commit":
                self.lost = None
                raise WorkerError("WORKER_UNAVAILABLE")
        if action == ["cancel"]:
            self.executions[eid].update(status="CANCEL_PENDING", termination_confirmed=False)
            if self.lost == "cancel":
                self.lost = None
                raise WorkerError("WORKER_UNAVAILABLE")
        return dict(self.executions[eid])

    async def close(self):
        pass


@pytest.mark.asyncio
async def test_manager_slot_queue_and_fenced_idle_pg(clean_database, tmp_path):
    db, worker = clean_database, ProtocolWorker()
    limits = Limits(slots=1, queue=1, user_queue=1, wait_seconds=1, idle_seconds=1)
    manager = SandboxManager(db, worker, SnapshotStore.initialize(tmp_path / "arena", 4), limits)
    user, other = await new_principal(db), await new_principal(db)
    first, same_user, last = await seed_run(db, user), await seed_run(db, user), await seed_run(db, other)
    # 调用前的普通 Workspace 提交没有 Sandbox 状态。
    async with db.session() as s:
        assert await s.scalar(select(func.count()).select_from(SandboxOwnerRow)) == 0
    i1, i2, i3 = [(await invocation(db, item))[0] for item in (first, same_user, last)]
    with pytest.raises(SandboxError, match="TASK_NOT_FOUND"):
        await manager.acquire_or_get_sandbox(other, first, i1)
    replies = await asyncio.gather(*(manager.acquire_or_get_sandbox(user, first, i1) for _ in range(3)))
    assert len({item["sandbox_id"] for item in replies}) == 1 and worker.creates == 1
    queued = await manager.acquire_or_get_sandbox(user, same_user, i2)
    assert queued["state"] == "QUEUED"
    assert await manager.acquire_or_get_sandbox(user, same_user, i2) == queued
    with pytest.raises(SandboxError, match="QUEUE_FULL"):
        await manager.acquire_or_get_sandbox(other, last, i3)
    async with db.session() as s:
        owner = await manager._owner(s, first.run_id)
        sandbox = await manager._live(s, owner.id)
    live = await worker.request(owner, sandbox, "GET")
    assert not await manager.mark_safe_idle(owner, sandbox, live)
    assert not await manager.reclaim_sandbox(owner, sandbox)
    await asyncio.sleep(1.05)
    with pytest.raises(SandboxError, match="QUEUE_TIMEOUT"):
        await manager.acquire_or_get_sandbox(user, same_user, i2)
    await close_run(db, first)
    assert await manager.mark_safe_idle(owner, sandbox, live)
    assert not await manager.reclaim_sandbox(owner, sandbox)
    await asyncio.sleep(1.05)
    worker.lost = "reclaim"
    with pytest.raises(WorkerError):
        await manager.reclaim_sandbox(owner, sandbox)
    async with db.session() as s:
        pending = await s.get(SandboxLeaseRow, sandbox.id)
        assert pending.state == "RECLAIMING" and pending.released_at is None
    await manager.reconcile_owner(owner, pending)
    assert (await manager.acquire_or_get_sandbox(other, last, i3))["state"] == "READY"


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_occupy_queue_capacity(clean_database, tmp_path):
    db = clean_database
    worker = ProtocolWorker()
    manager = SandboxManager(db, worker, SnapshotStore.initialize(tmp_path / "arena", 2),
                             Limits(slots=1, queue=1, user_queue=1))
    principal = await new_principal(db)
    active, cancelled, next_run = [await seed_run(db, principal) for _ in range(3)]
    first, second, third = [(await invocation(db, run))[0] for run in (active, cancelled, next_run)]
    assert (await manager.acquire_or_get_sandbox(principal, active, first))["state"] == "READY"
    assert (await manager.acquire_or_get_sandbox(principal, cancelled, second))["state"] == "QUEUED"
    await DurableRunControlService(db).request_cancel(cancelled.run_id, "REQUEST_CANCELLED")
    assert (await manager.acquire_or_get_sandbox(principal, next_run, third))["state"] == "QUEUED"
    assert worker.creates == 1


@pytest.mark.asyncio
async def test_two_deployments_reserve_distinct_slots_in_one_arena(clean_database, tmp_path):
    db = clean_database
    store = SnapshotStore.initialize(tmp_path / "arena", 2)
    first, second = ProtocolWorker(), ProtocolWorker()
    second.deployment = "other-lab"
    second.contents = pack({"b.txt": b"distinct"})
    managers = (SandboxManager(db, first, store), SandboxManager(db, second, SnapshotStore(store.path, 2)))
    users = [await new_principal(db) for _ in managers]
    leases = [await seed_run(db, user) for user in users]

    async def commit(manager, user, lease):
        op, args = await invocation(db, lease)
        await manager.acquire_or_get_sandbox(user, lease, op)
        execution = await manager.submit_execution(user, lease, op, args)
        result = await manager.commit_workspace(user, execution["execution_id"])
        assert result["state"] == "SUCCEEDED"
        return await manager.read_workspace(user, lease.run_id)

    assert await asyncio.gather(*(commit(*args) for args in zip(managers, users, leases, strict=True))) == [
        first.contents, second.contents,
    ]
    async with db.session() as session:
        assert set(await session.scalars(select(SandboxSnapshotRow.slot))) == {0, 1}


@pytest.mark.asyncio
async def test_manager_snapshot_cas_lost_receipts_and_hard_budget_pg(clean_database, tmp_path, monkeypatch):
    db, worker = clean_database, ProtocolWorker()
    store = SnapshotStore.initialize(tmp_path / "arena", 2)
    manager = SandboxManager(db, worker, store)
    user = await new_principal(db)
    lease = await seed_run(db, user)
    op, args = await invocation(db, lease)
    await manager.acquire_or_get_sandbox(user, lease, op)
    worker.lost = "execute"
    initial = await manager.submit_execution(user, lease, op, args)
    assert initial["state"] == "INDETERMINATE"
    eid = initial["execution_id"]
    assert (await manager.submit_execution(user, lease, op, args))["execution_id"] == eid
    assert worker.launches == 1
    assert (await manager.query_execution(user, eid))["state"] == "QUIESCING"
    worker.lost = "commit"
    with pytest.raises(WorkerError):
        await manager.commit_workspace(user, eid)
    assert (await manager.query_execution(user, eid))["state"] == "PUBLISHING"
    assert await manager.read_workspace(user, lease.run_id) == worker.contents

    # 新 Manager 对同一个已发布槽重复 ACK，不执行脚本或重写发布版本。
    second = SandboxManager(db, worker, SnapshotStore(store.path, store.slots))
    assert (await second.commit_workspace(user, eid))["state"] == "SUCCEEDED"
    original = worker.contents
    worker.contents = pack({"changed.txt": b"would be new"})
    nxt, args = await invocation(db, lease)
    next_result = await second.submit_execution(user, lease, nxt, args)
    nid = next_result["execution_id"]
    next_error = OSError("synthetic write failure")
    with monkeypatch.context() as scoped:
        def fail(*a):
            raise next_error

        scoped.setattr(second.store, "write", fail)
        with pytest.raises(SandboxError, match="SNAPSHOT_WRITE_FAILED"):
            await second.commit_workspace(user, nid)
    assert await second.read_workspace(user, lease.run_id) == original

    # 真实 Run Owner 关闭了任务，原 frozen 数据之后不得发布。
    await close_run(db, lease)
    with pytest.raises(SandboxError, match="STALE_SNAPSHOT"):
        await second.commit_workspace(user, nid)
    assert await second.read_workspace(user, lease.run_id) == original
    async with db.session() as s:
        versions = (await s.scalars(select(SandboxSnapshotRow).order_by(SandboxSnapshotRow.version))).all()
        assert [v.state for v in versions] == ["PUBLISHED", "REJECTED"]
        assert [v.slot for v in versions] == [0, 1]


@pytest.mark.asyncio
async def test_new_fence_recovers_published_worker_ack_without_reissuing_commit(clean_database, tmp_path, monkeypatch):
    db, worker = clean_database, ProtocolWorker()
    manager = SandboxManager(db, worker, SnapshotStore.initialize(tmp_path / "arena", 2))
    user = await new_principal(db)
    lease = await seed_run(db, user)
    operation, arguments = await invocation(db, lease)
    await manager.acquire_or_get_sandbox(user, lease, operation)
    execution = await manager.submit_execution(user, lease, operation, arguments)
    eid = execution["execution_id"]
    worker.lost = "commit"
    with pytest.raises(WorkerError, match="WORKER_UNAVAILABLE"):
        await manager.commit_workspace(user, eid)
    assert (await manager.query_execution(user, eid))["state"] == "PUBLISHING"
    run_control = DurableRunControlService(db)
    assert await run_control.release(lease)
    current = await run_control.claim(lease.run_id, "sandbox-recovery", recovering=True)
    assert current.fencing_token > lease.fencing_token
    request = worker.request

    async def read_only_commit(owner, lease, method, suffix="", **kwargs):
        assert not suffix.endswith("/commit")
        return await request(owner, lease, method, suffix, **kwargs)

    monkeypatch.setattr(worker, "request", read_only_commit)
    await manager.reconcile_once()
    assert (await manager.query_execution(user, eid))["state"] == "SUCCEEDED"
    assert worker.launches == 1
    assert await manager.read_workspace(user, lease.run_id) == worker.contents


@pytest.mark.asyncio
async def test_manager_enforces_reserved_storage_with_concurrent_snapshot_writers(clean_database, tmp_path, monkeypatch):
    db, worker = clean_database, ProtocolWorker()
    store = SnapshotStore.initialize(tmp_path / "arena", 1)
    manager = SandboxManager(db, worker, store, Limits(staging=1, owner_snapshots=1))
    first, second = await new_principal(db), await new_principal(db)
    one, two = await seed_run(db, first), await seed_run(db, second)

    async def run(user, lease):
        op, args = await invocation(db, lease)
        await manager.acquire_or_get_sandbox(user, lease, op)
        return (await manager.submit_execution(user, lease, op, args))["execution_id"]

    eid, other = await run(first, one), await run(second, two)
    with monkeypatch.context() as scoped:
        def fail(*_):
            raise OSError("synthetic arena write failure")

        scoped.setattr(store, "write", fail)
        with pytest.raises(SandboxError, match="SNAPSHOT_WRITE_FAILED"):
            await manager.commit_workspace(first, eid)
        with pytest.raises(SandboxError, match="STAGING_CAPACITY"):
            await manager.commit_workspace(second, other)
    assert (await manager.commit_workspace(first, eid))["state"] == "SUCCEEDED"
    with pytest.raises(SandboxError, match="SANDBOX_SNAPSHOT_CAPACITY"):
        await manager.commit_workspace(second, other)
    op, args = await invocation(db, one)
    child = (await manager.submit_execution(first, one, op, args))["execution_id"]
    with pytest.raises(SandboxError, match="OWNER_SNAPSHOT_CAPACITY"):
        await manager.commit_workspace(first, child)


@pytest.mark.asyncio
async def test_manager_create_and_cancel_response_loss_keeps_same_intents(clean_database, tmp_path, monkeypatch):
    db, worker = clean_database, ProtocolWorker()
    manager = SandboxManager(db, worker, SnapshotStore.initialize(tmp_path / "arena", 2))
    user = await new_principal(db)
    lease = await seed_run(db, user)
    op, args = await invocation(db, lease)
    real_provision = manager.provision

    async def stopped_before_worker(*_):
        raise WorkerError("CONTROLLER_STOPPED_BEFORE_PROVISION")

    with monkeypatch.context() as guarded:
        guarded.setattr(manager, "provision", stopped_before_worker)
        with pytest.raises(WorkerError):
            await manager.acquire_or_get_sandbox(user, lease, op)
    async with db.session() as s:
        owner = await manager._owner(s, lease.run_id)
        pending = await manager._live(s, owner.id)
        assert not pending.create_requested and worker.creates == 0
    worker.lost = "create"
    with pytest.raises(WorkerError):
        await real_provision(owner, pending)
    async with db.session() as s:
        pending = await s.get(SandboxLeaseRow, pending.id)
        assert pending.create_requested and pending.released_at is None
    assert (await manager.reconcile_owner(owner, pending))["sandbox_id"] == pending.id
    assert worker.creates == 1

    eid = (await manager.submit_execution(user, lease, op, args))["execution_id"]
    worker.lost = "cancel"
    with pytest.raises(WorkerError):
        await manager.cancel_execution(user, eid)
    result = await manager.query_execution(user, eid)
    async with db.session() as s:
        held = await s.get(SandboxLeaseRow, pending.id)
        assert held.released_at is None and result["receipt"]["termination_confirmed"] is False
        assert result["cancel_requested"]


@pytest.mark.asyncio
async def test_reclaim_claim_excludes_new_generation_until_physical_release(clean_database, tmp_path, monkeypatch):
    from dataclasses import replace
    from core.runtime.durable_approval import DurableApprovalService
    from tests.test_stage7_wp2_durable_hitl import _request

    db, worker = clean_database, ProtocolWorker()
    manager = SandboxManager(db, worker, SnapshotStore.initialize(tmp_path / "arena", 2), Limits(idle_seconds=1))
    user = await new_principal(db)
    lease = await seed_run(db, user)
    op, _ = await invocation(db, lease)
    first = await manager.acquire_or_get_sandbox(user, lease, op)
    await DurableToolInvocationService(db).committed(lease=lease, invocation_id=op)
    await DurableApprovalService(db).create(replace(_request(lease.run_id), step_id="answer"))
    async with db.session() as s:
        owner = await manager._owner(s, lease.run_id)
        sandbox = await manager._live(s, owner.id)
    assert await manager.mark_safe_idle(owner, sandbox, await worker.request(owner, sandbox, "GET"))
    await asyncio.sleep(1.05)
    started, unblock = asyncio.Event(), asyncio.Event()
    send = worker.request

    async def delay(*args, **kwargs):
        if len(args) > 3 and args[3] == "/reclaim":
            started.set()
            await unblock.wait()
        return await send(*args, **kwargs)

    monkeypatch.setattr(worker, "request", delay)
    release = asyncio.create_task(manager.reclaim_sandbox(owner, sandbox))
    try:
        await asyncio.wait_for(started.wait(), 2)
        new, args = await invocation(db, lease, "print('after clean shutdown')")
        seen = await manager.acquire_or_get_sandbox(user, lease, new)
        assert seen["state"] == "RECLAIMING" and seen["sandbox_id"] == first["sandbox_id"]
        with pytest.raises(SandboxError, match="SANDBOX_NOT_READY"):
            await manager.submit_execution(user, lease, new, args)
        assert worker.creates == 1
    finally:
        unblock.set()
        assert await release
    second = await manager.acquire_or_get_sandbox(user, lease, new)
    assert second["generation"] == 2 and second["container_id"] != first["container_id"]
