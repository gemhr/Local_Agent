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
