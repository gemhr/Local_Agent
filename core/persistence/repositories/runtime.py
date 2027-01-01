#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Runtime 持久化的 narrow repositories。

契约（Stage6-WP0 冻结）：

* 每个函数只接收调用方提供的 ``AsyncSession``；
* **禁止** ``commit()`` / ``rollback()`` / ``session.begin()`` / 新建 Session；
* 只做 INSERT / SELECT / UPDATE / DELETE 与必要的 ``flush()``；
* 事务边界与重试预算由 Transaction Owner（Application Service / Store）持有。
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from core.persistence.models import (
    EventConsumptionCheckpointRow,
    RuntimeEventJournalRow,
    RuntimeSnapshotRow,
    SpaceRow,
    UserRow,
    WorkflowRunRow,
    WorkflowStepRunRow,
    WorkflowTaskEventRow,
)
from core.persistence.repositories.workflow_approvals import consume_approval, require_dispatch_approval
from core.persistence.repositories.spaces import SpaceRepository
from core.runtime.execution_aggregate import canonical_payload_digest

if TYPE_CHECKING:
    from core.agent_platform.runtime_adapter import RuntimeRequest

__all__ = [
    "delete_journal_rows_for_run",
    "insert_checkpoint",
    "insert_journal_row",
    "insert_snapshot_row",
    "lock_run_scope",
    "select_checkpoint",
    "select_journal_by_event_id",
    "journal_append_state",
    "select_journal_page",
    "select_last_checkpoint_sequence",
    "select_last_journal_sequence",
    "select_latest_snapshot",
    "select_snapshot_by_id",
    "select_snapshots_for_run",
    "select_terminal_sequences",
]


# ---------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------


async def lock_run_scope(session: AsyncSession, run_id: str) -> None:
    """取得 run 级 transaction-scoped advisory lock。

    ``pg_advisory_xact_lock`` 在事务结束时自动释放，锁序恒为单键，因此不存在
    交叉加锁导致的死锁。它把同一 Run 的 read-decide-insert 串行化，使并发
    append 得到确定性的 typed 结果，而不是随机撞唯一约束。

    这是**明确声明的锁范围**：只锁定调用方传入的 run_id，不锁其它 Run，也不
    锁全表。
    """
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(run_id, 0)))
    )


async def workflow_claim_allowed(
    session: AsyncSession, run_id: str, runtime_kind: str, request: RuntimeRequest | None, *,
    runtime_target_digest: str | None = None, recovering: bool = False,
    already_admitted: bool = False, workflow_artifact_check=None, repair_only: bool = False,
) -> bool:
    """在调用方持有的 Run 锁下核对实际执行请求与持久预留。"""
    step = await session.scalar(select(WorkflowStepRunRow).where(WorkflowStepRunRow.platform_run_id == run_id))
    if step is None:
        task_id = await session.scalar(select(WorkflowTaskEventRow.task_id).where(
            WorkflowTaskEventRow.platform_run_id == run_id))
        if task_id is not None:
            from core.persistence.repositories.workflow_checkpoints import accept_native, current_catalog
            if recovering and already_admitted and runtime_kind == "NATIVE" and request is None:
                from core.persistence.models import RuntimeRunExecutionRow
                root = await session.get(RuntimeRunExecutionRow, run_id)
                parent = await session.get(WorkflowRunRow, task_id, with_for_update=True)
                pending = parent.checkpoint.get("pending") or {}
                event = await session.scalar(select(WorkflowTaskEventRow).filter_by(platform_run_id=run_id))
                return bool(root and root.execution_policy == "durable-agent-loop.v2"
                            and parent.mode == "graph" and not parent.checkpoint.get("mission_cycle")
                            and parent.status == "RUNNING" and not parent.cancel_requested
                            and pending.get("asset") and pending == event.facts
                            and parent.checkpoint["cursor"] == pending["step"]
                            and parent.checkpoint["step_assets"][pending["step"]] == pending["asset"]
                            and await current_catalog(session, parent))
            return (runtime_kind == "NATIVE" and not already_admitted and not recovering
                    and request is not None and await accept_native(session, task_id, run_id, request))
        return not repair_only and (request is None or request.workflow_dispatch_token is None)
    if step.runtime_kind != runtime_kind or step.status != "RESERVED":
        return False
    if recovering:
        return True
    if (request is None or request.workflow_dispatch_token is None
            or request.workflow_dispatch_token != step.dispatch_token):
        return False
    access = request.memory_access_context
    run = await session.get(WorkflowRunRow, step.workflow_run_id)
    if runtime_kind == "OPENCODE" and repair_only != (run.repair_baseline is not None):
        return False
    matches = (
        request.run_id == run_id
        and request.agent_id == step.agent_id
        and request.agent_version == step.agent_version
        and canonical_payload_digest(request.input) == step.input_digest
        and request.runtime_instance_id == step.runtime_instance_id
        and runtime_target_digest == step.runtime_target_digest
        and (runtime_kind not in {"OPENCODE", "DSH"} or runtime_target_digest is not None)
        and access is not None and access.principal_kind == "HUMAN"
        and access.tenant_id == run.tenant_id and access.user_id == str(run.owner_user_id)
        and access.agent_id == request.agent_id
        and access.session_id == request.session_id == f"{run.workflow_run_id}:{step.step_id}"
    )
    if not matches:
        return False
    if runtime_kind == "DSH" and (
        run.space_id is None or run.repair_baseline is not None or step.position != 0
        or run.cancel_requested or run.status != "RUNNING" or run.current_step != step.position
    ):
        return False
    if run.space_id is not None and not already_admitted:
        user = await session.get(UserRow, run.owner_user_id)
        if user is None or user.disabled_at is not None or user.principal_kind != "HUMAN" or user.tenant_id != run.tenant_id:
            return False
        current = await session.execute(
            SpaceRepository.visible_to(run.tenant_id, run.owner_user_id).where(SpaceRow.id == run.space_id)
        )
        if current.one_or_none() is None:
            return False
    if run.repair_baseline is not None and not already_admitted:
        if run.cancel_requested or run.status != "RUNNING" or run.current_step != step.position:
            return False
        if runtime_kind == "OPENCODE":
            return step.position == 1 and step.bound_input == request.input
        from core.incidents.models import InvestigationRow

        investigation = await session.scalar(select(InvestigationRow).where(
            InvestigationRow.run_id == run_id, InvestigationRow.incident_id == run.handoff_input["incident_id"],
            InvestigationRow.session_id == request.session_id, InvestigationRow.agent_id == request.agent_id,
            InvestigationRow.agent_version == request.agent_version,
        ))
        return step.position == 0 and investigation is not None
    if runtime_kind == "NATIVE" and not already_admitted and (
        run.handoff_input is not None or step.bound_input is not None or run.approval_phase is not None
    ):
        # 只读 Workflow 状态，避免逆序获取已由 prepare/cancel 持有的 Workflow 行锁。
        if (run.handoff_input is None or run.cancel_requested or run.status != "RUNNING" or run.current_step != step.position
                or step.position != 1 or step.bound_input != request.input or workflow_artifact_check is None):
            return False
        approval = await require_dispatch_approval(session, run, step) if run.approval_phase is not None else None
        await workflow_artifact_check(session, run, step, request.input)
        if approval is not None:
            # 与首次 fence 同事务提交。产物复核失败或接纳回滚时不消费批准。
            consume_approval(approval)
    return True


async def select_journal_by_event_id(
    session: AsyncSession, event_id: str
) -> RuntimeEventJournalRow | None:
    result = await session.execute(
        select(RuntimeEventJournalRow).where(
            RuntimeEventJournalRow.event_id == event_id
        )
    )
    return result.scalar_one_or_none()


async def journal_append_state(session: AsyncSession, event_id: str, run_id: str,
                               sequence: int, terminal_type: str):
    """调用者先持有 Run 锁。用同一条语句取得水位、终态及至多两条冲突记录。"""
    row = RuntimeEventJournalRow
    state = select(
        select(func.max(row.sequence)).where(row.run_id == run_id).scalar_subquery().label("last"),
        select(func.min(row.sequence)).where(row.run_id == run_id,
            row.event_type == terminal_type).scalar_subquery().label("terminal"),
    ).subquery()
    matches = await session.execute(
        select(state.c.last, state.c.terminal, row).select_from(state).outerjoin(
            row, (row.event_id == event_id) | ((row.run_id == run_id) & (row.sequence == sequence))
        )
    )
    by_id = by_sequence = None
    for last, terminal, candidate in matches:
        if candidate is not None:
            if candidate.event_id == event_id:
                by_id = candidate
            if candidate.run_id == run_id and candidate.sequence == sequence:
                by_sequence = candidate
    return by_id, by_sequence, last, terminal


async def select_last_journal_sequence(
    session: AsyncSession, run_id: str
) -> int | None:
    result = await session.execute(
        select(func.max(RuntimeEventJournalRow.sequence)).where(
            RuntimeEventJournalRow.run_id == run_id
        )
    )
    value = result.scalar_one_or_none()
    return None if value is None else int(value)


async def select_terminal_sequences(
    session: AsyncSession, run_id: str, terminal_event_type: str
) -> tuple[int, ...]:
    """读取全部终态 sequence；用于只读校验终态不变量。"""
    result = await session.execute(
        select(RuntimeEventJournalRow.sequence)
        .where(
            RuntimeEventJournalRow.run_id == run_id,
            RuntimeEventJournalRow.event_type == terminal_event_type,
        )
        .order_by(RuntimeEventJournalRow.sequence.asc())
    )
    return tuple(int(value) for value in result.scalars().all())


async def select_journal_page(
    session: AsyncSession, run_id: str, after_sequence: int, limit: int
) -> tuple[RuntimeEventJournalRow, ...]:
    result = await session.execute(
        select(RuntimeEventJournalRow)
        .where(
            RuntimeEventJournalRow.run_id == run_id,
            RuntimeEventJournalRow.sequence > after_sequence,
        )
        .order_by(RuntimeEventJournalRow.sequence.asc())
        .limit(limit)
    )
    return tuple(result.scalars().all())


async def insert_journal_row(
    session: AsyncSession, values: dict[str, object]
) -> None:
    session.add(RuntimeEventJournalRow(**values))
    await session.flush()


async def delete_journal_rows_for_run(
    session: AsyncSession, run_id: str
) -> int:
    result = await session.execute(
        delete(RuntimeEventJournalRow).where(
            RuntimeEventJournalRow.run_id == run_id
        )
    )
    return int(result.rowcount or 0)


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


async def select_snapshot_by_id(
    session: AsyncSession, snapshot_id: str
) -> RuntimeSnapshotRow | None:
    result = await session.execute(
        select(RuntimeSnapshotRow).where(
            RuntimeSnapshotRow.snapshot_id == snapshot_id
        )
    )
    return result.scalar_one_or_none()


async def select_latest_snapshot(
    session: AsyncSession, run_id: str
) -> RuntimeSnapshotRow | None:
    result = await session.execute(
        select(RuntimeSnapshotRow)
        .where(RuntimeSnapshotRow.run_id == run_id)
        .order_by(
            RuntimeSnapshotRow.created_at.desc(),
            RuntimeSnapshotRow.snapshot_id.asc(),
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def select_snapshots_for_run(
    session: AsyncSession, run_id: str, limit: int
) -> tuple[RuntimeSnapshotRow, ...]:
    result = await session.execute(
        select(RuntimeSnapshotRow)
        .where(RuntimeSnapshotRow.run_id == run_id)
        .order_by(
            RuntimeSnapshotRow.created_at.desc(),
            RuntimeSnapshotRow.snapshot_id.asc(),
        )
        .limit(limit)
    )
    return tuple(result.scalars().all())


async def insert_snapshot_row(
    session: AsyncSession, values: dict[str, object]
) -> None:
    session.add(RuntimeSnapshotRow(**values))
    await session.flush()


# ---------------------------------------------------------------------------
# Event consumption checkpoint
# ---------------------------------------------------------------------------


async def select_checkpoint(
    session: AsyncSession, consumer_id: str, event_id: str
) -> EventConsumptionCheckpointRow | None:
    result = await session.execute(
        select(EventConsumptionCheckpointRow).where(
            EventConsumptionCheckpointRow.consumer_id == consumer_id,
            EventConsumptionCheckpointRow.event_id == event_id,
        )
    )
    return result.scalar_one_or_none()


async def select_last_checkpoint_sequence(
    session: AsyncSession, consumer_id: str, run_id: str
) -> int | None:
    result = await session.execute(
        select(func.max(EventConsumptionCheckpointRow.sequence)).where(
            EventConsumptionCheckpointRow.consumer_id == consumer_id,
            EventConsumptionCheckpointRow.run_id == run_id,
        )
    )
    value = result.scalar_one_or_none()
    return None if value is None else int(value)


async def insert_checkpoint(
    session: AsyncSession,
    *,
    consumer_id: str,
    event_id: str,
    run_id: str,
    sequence: int,
    processed_at: datetime,
) -> None:
    session.add(
        EventConsumptionCheckpointRow(
            consumer_id=consumer_id,
            event_id=event_id,
            run_id=run_id,
            sequence=sequence,
            processed_at=processed_at,
        )
    )
    await session.flush()


async def checkpoint_progress(session, consumer_id, records):
    row = EventConsumptionCheckpointRow
    seen = await session.scalars(select(row).where(
        row.consumer_id == consumer_id,
        row.event_id.in_([record.event_id for record in records]),
    ))
    last = await session.execute(select(row.run_id, func.max(row.sequence)).where(
        row.consumer_id == consumer_id,
        row.run_id.in_({record.run_id for record in records}),
    ).group_by(row.run_id))
    return {point.event_id: point for point in seen}, dict(last.all())


async def insert_checkpoints(session, checkpoints):
    row = EventConsumptionCheckpointRow
    inserted = await session.scalars(insert(row).values([
        dict(consumer_id=p.consumer_id, event_id=p.event_id, run_id=p.run_id,
             sequence=p.sequence, processed_at=p.processed_at)
        for p in checkpoints
    ]).on_conflict_do_nothing().returning(row.event_id))
    return set(inserted)
