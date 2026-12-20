import asyncio
from datetime import datetime, timedelta, UTC
from uuid import uuid4

import pytest
from sqlalchemy import select

from core.persistence.models import WorkflowRunRow, WorkflowTaskEventRow, WorkflowVersionRow
from core.persistence.repositories.workflow_checkpoints import claim_task, lock_checkpoint, reserve_visit, settle_visit
from core.persistence.repositories.workflows import WorkflowRepository


async def seed_task(db):
    key = str(uuid4())
    async with db.transaction() as session:
        session.add(WorkflowVersionRow(workflow_id=key, workflow_version="1", definition_digest="a"*64))
        await session.flush()
        session.add(WorkflowRunRow(workflow_run_id=key, workflow_id=key, workflow_version="1",
            definition_digest="a"*64, tenant_id="00000000-0000-0000-0000-000000000001",
            owner_user_id=uuid4(), request_id=str(uuid4()), mode="graph", status="PENDING",
            current_step=0, cancel_requested=False, deadline=datetime.now(UTC)+timedelta(minutes=5),
            checkpoint=dict(version=1, visit=0, limits={}, remaining=dict(input_tokens=32, output_tokens=8, total_tokens=40, models=2, tools=1, visits=2, runs=2))))
    return key


@pytest.mark.asyncio
async def test_owner_fence_and_pending_budget(clean_database):
    db = clean_database
    key = await seed_task(db)
    assert await WorkflowRepository(db).read(key) == (None, ())

    async def claim(owner):
        async with db.transaction() as session:
            return await claim_task(session, key, owner)

    claims = await asyncio.gather(claim("a"), claim("b"))
    assert claims.count(None) == 1
    owner = "ab"[claims.index((1, 0))]
    async def reserve():
        async with db.transaction() as session:
            row = await lock_checkpoint(session, key, owner, 1, 0)
            with pytest.raises(ValueError, match="BUDGET_EXHAUSTED"):
                reserve_visit(session, row, "read", "a"*64, dict(models=2, tools=1, input_tokens=33, output_tokens=8, total_tokens=41))
            return reserve_visit(session, row, "read", "a"*64, dict(models=2, tools=1, input_tokens=32, output_tokens=8, total_tokens=40))

    attempts = await asyncio.gather(reserve(), reserve(), return_exceptions=True)
    assert [str(e) for e in attempts if isinstance(e, ValueError)] == ["TASK_STALE_CHECKPOINT"]
    pending, = [r for r in attempts if isinstance(r, dict)]
    async with db.transaction() as session:
        row = await lock_checkpoint(session, key, owner, 1, 1)
        with pytest.raises(ValueError, match="RECONCILIATION"):
            reserve_visit(session, row, "read", "a"*64, dict(models=0, tools=0))
        settle_visit(session, row, pending["intent"], dict(models=1, tools=0, input_tokens=24, output_tokens=7, total_tokens=31), [])
        with pytest.raises(ValueError, match="MISMATCH"):
            settle_visit(session, row, pending["intent"], dict(models=1, tools=0, input_tokens=24, output_tokens=7, total_tokens=31), [])
    async with db.transaction() as session:
        row = await session.get(WorkflowRunRow, key)
        assert row.checkpoint["remaining"] == dict(models=1, tools=1, visits=1, runs=1, input_tokens=8, output_tokens=1, total_tokens=9)
        assert list(await session.scalars(select(WorkflowTaskEventRow.kind).where(
            WorkflowTaskEventRow.task_id == key).order_by(WorkflowTaskEventRow.sequence))) == ["RESERVED", "SETTLED"]


@pytest.mark.asyncio
async def test_recovery_scan_survives_lock_timeout(clean_database, monkeypatch):
    from sqlalchemy import text
    from core.agent_platform import task_loop
    from core.agent_platform.workflow import WorkflowService
    from core.persistence.errors import PersistenceError, DatabaseErrorCode
    from tests._pg_fixtures import Database, DatabaseConfig, test_database_url

    db = Database(DatabaseConfig(test_database_url(), lock_timeout_ms=300))
    service = WorkflowService(WorkflowRepository(db), {}, None, None, None, None, None)
    failed, recovered = asyncio.Event(), asyncio.Event()
    scan = task_loop.reconcile_tasks

    async def observe(database):
        try:
            await scan(database)
        except PersistenceError as error:
            assert error.error_code == DatabaseErrorCode.DATABASE_LOCK_TIMEOUT
            failed.set()
            raise
        recovered.set()

    monkeypatch.setattr(task_loop, "reconcile_tasks", observe)
    try:
        async with clean_database.transaction() as s:
            await s.execute(text("LOCK TABLE workflow_runs IN ACCESS EXCLUSIVE MODE"))
            service.start_recovery()
            task = service._recovery
            service.start_recovery()
            assert service._recovery is task
            await asyncio.wait_for(failed.wait(), 4)
        await asyncio.wait_for(recovered.wait(), 9)
        assert not task.done()
    finally:
        await asyncio.wait_for(service.close(), 2)
        await db.engine.dispose()
    service.start_recovery()
    assert task.cancelled() and service._recovery is task


@pytest.mark.asyncio
async def test_recovery_failure_restart_and_backoff_shutdown(clean_database, monkeypatch):
    from core.agent_platform import task_loop
    from core.agent_platform.workflow import WorkflowService
    from core.persistence.errors import PersistenceError, DatabaseErrorCode

    service = WorkflowService(WorkflowRepository(clean_database), {}, None, None, None, None, None)
    retrying = asyncio.Event()

    async def fail(db):
        if not service._recovery.done() and service._recovery is first:
            raise PersistenceError(DatabaseErrorCode.DATABASE_SCHEMA_INCOMPATIBLE, operation="transaction")
        retrying.set()
        raise PersistenceError(DatabaseErrorCode.DATABASE_UNAVAILABLE, operation="transaction")

    monkeypatch.setattr(task_loop, "reconcile_tasks", fail)
    service.start_recovery()
    first = service._recovery
    with pytest.raises(PersistenceError):
        await first
    service.start_recovery()
    await asyncio.wait_for(retrying.wait(), 2)
    await asyncio.wait_for(service.close(), 2)
    assert service._recovery.cancelled()
