#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""基于 Event ID checkpoint 的幂等消费基础设施。"""

from __future__ import annotations

import asyncio
import inspect
import threading
from contextlib import AsyncExitStack
from weakref import WeakValueDictionary
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Protocol

from sqlalchemy.exc import IntegrityError

from core.persistence.database import Database
from core.persistence.errors import PersistenceError
from core.persistence.repositories import runtime as checkpoint_repository
from core.runtime.awaitable_compat import resolve
from core.runtime.event_journal import JournalRecord


class EventConsumptionStatus(str, Enum):
    PROCESSED = "PROCESSED"
    DUPLICATE = "DUPLICATE"


class ConsumerErrorCode(str, Enum):
    OUT_OF_ORDER = "OUT_OF_ORDER"
    CHECKPOINT_CONFLICT = "CHECKPOINT_CONFLICT"
    CHECKPOINT_STORE_FAILED = "CHECKPOINT_STORE_FAILED"


class EventConsumerError(Exception):
    """不包含 Payload、SQL 或本地路径的安全 Consumer 错误。"""

    def __init__(self, error_code: ConsumerErrorCode, safe_message: str) -> None:
        self.error_code = error_code
        self.safe_message = safe_message
        super().__init__(f"{safe_message} (error_code={error_code.value})")


def _require_text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串")


def _require_positive_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} 必须是正整数且不能是 bool")


@dataclass(frozen=True, slots=True)
class EventConsumptionCheckpoint:
    consumer_id: str
    event_id: str
    run_id: str
    sequence: int
    processed_at: datetime

    def __post_init__(self) -> None:
        _require_text(self.consumer_id, "consumer_id")
        _require_text(self.event_id, "event_id")
        _require_text(self.run_id, "run_id")
        _require_positive_int(self.sequence, "sequence")
        if (
            not isinstance(self.processed_at, datetime)
            or self.processed_at.tzinfo is None
            or self.processed_at.utcoffset() is None
            or self.processed_at.utcoffset().total_seconds() != 0
        ):
            raise ValueError("processed_at 必须是 timezone-aware UTC")


class EventConsumptionCheckpointStore(Protocol):
    async def get(
        self, consumer_id: str, event_id: str
    ) -> EventConsumptionCheckpoint | None: ...

    async def last_sequence(self, consumer_id: str, run_id: str) -> int | None: ...

    async def save(self, checkpoint: EventConsumptionCheckpoint) -> None: ...

    def processing_lock(self, consumer_id: str, run_id: str) -> asyncio.Lock: ...

    async def close(self) -> None: ...


class _ProcessingLocks:
    def __init__(self) -> None:
        self._processing_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._processing_locks_guard = threading.Lock()

    def processing_lock(self, consumer_id: str, run_id: str) -> asyncio.Lock:
        _require_text(consumer_id, "consumer_id")
        _require_text(run_id, "run_id")
        key = (consumer_id, run_id)
        with self._processing_locks_guard:
            lock = self._processing_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._processing_locks[key] = lock
            return lock


class InMemoryEventConsumptionCheckpointStore(_ProcessingLocks):
    def __init__(self) -> None:
        super().__init__()
        self._checkpoints: dict[
            tuple[str, str], EventConsumptionCheckpoint
        ] = {}
        self._lock = threading.RLock()
        self._closed = False

    def get(
        self, consumer_id: str, event_id: str
    ) -> EventConsumptionCheckpoint | None:
        _require_text(consumer_id, "consumer_id")
        _require_text(event_id, "event_id")
        with self._lock:
            self._ensure_open()
            return self._checkpoints.get((consumer_id, event_id))

    def last_sequence(self, consumer_id: str, run_id: str) -> int | None:
        _require_text(consumer_id, "consumer_id")
        _require_text(run_id, "run_id")
        with self._lock:
            self._ensure_open()
            values = [
                checkpoint.sequence
                for checkpoint in self._checkpoints.values()
                if checkpoint.consumer_id == consumer_id
                and checkpoint.run_id == run_id
            ]
            return max(values, default=None)

    def save(self, checkpoint: EventConsumptionCheckpoint) -> None:
        if not isinstance(checkpoint, EventConsumptionCheckpoint):
            raise TypeError("checkpoint 必须是 EventConsumptionCheckpoint")
        with self._lock:
            self._ensure_open()
            key = (checkpoint.consumer_id, checkpoint.event_id)
            existing = self._checkpoints.get(key)
            if existing is not None:
                if (
                    existing.run_id == checkpoint.run_id
                    and existing.sequence == checkpoint.sequence
                ):
                    return
                raise EventConsumerError(
                    ConsumerErrorCode.CHECKPOINT_CONFLICT,
                    "Consumer checkpoint 的 event_id 冲突",
                )
            for item in self._checkpoints.values():
                if (
                    item.consumer_id == checkpoint.consumer_id
                    and item.run_id == checkpoint.run_id
                    and item.sequence == checkpoint.sequence
                ):
                    raise EventConsumerError(
                        ConsumerErrorCode.CHECKPOINT_CONFLICT,
                        "Consumer checkpoint 的 sequence 冲突",
                    )
            self._checkpoints[key] = checkpoint

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def _ensure_open(self) -> None:
        if self._closed:
            raise EventConsumerError(
                ConsumerErrorCode.CHECKPOINT_STORE_FAILED,
                "Checkpoint Store 已关闭",
            )


class PostgresEventConsumptionCheckpointStore(_ProcessingLocks):
    """PostgreSQL Canonical checkpoint store；不存储 Event Payload。

    用途不变：仍然是 Runtime projection / local consumer 的**消费进度**，
    不是 Kafka Consumer Offset Authority（Kafka offset 属于 WP5）。

    保留语义：consumer identity、sequence progress、monotonic progression、
    duplicate / stale update 处理。

    并发实现：不再依赖 SQLite 的 autocommit INSERT + 捕获 IntegrityError，
    而是用 ``(consumer_id, event_id)`` 主键 + ``(consumer_id, run_id,
    sequence)`` 唯一约束，并在同一事务内先 SELECT 再 INSERT；唯一约束冲突
    通过**独立事务**重读判定，因此 duplicate 与 conflict 都得到确定性结果。
    """

    def __init__(self, database: "Database") -> None:
        super().__init__()
        if not isinstance(database, Database):
            raise TypeError("database must be a Database")
        self._database = database
        self._closed = False

    async def get(
        self, consumer_id: str, event_id: str
    ) -> EventConsumptionCheckpoint | None:
        _require_text(consumer_id, "consumer_id")
        _require_text(event_id, "event_id")
        self._ensure_open()
        try:
            async with self._database.session() as session:
                row = await checkpoint_repository.select_checkpoint(
                    session, consumer_id, event_id
                )
                return self._from_row(row) if row is not None else None
        except PersistenceError:
            raise
        except Exception as exc:
            raise EventConsumerError(
                ConsumerErrorCode.CHECKPOINT_STORE_FAILED,
                "PostgreSQL Checkpoint Store 读取失败",
            ) from exc

    async def last_sequence(
        self, consumer_id: str, run_id: str
    ) -> int | None:
        _require_text(consumer_id, "consumer_id")
        _require_text(run_id, "run_id")
        self._ensure_open()
        try:
            async with self._database.session() as session:
                return await checkpoint_repository.select_last_checkpoint_sequence(
                    session, consumer_id, run_id
                )
        except PersistenceError:
            raise
        except Exception as exc:
            raise EventConsumerError(
                ConsumerErrorCode.CHECKPOINT_STORE_FAILED,
                "PostgreSQL Checkpoint Store 读取失败",
            ) from exc

    async def save(self, checkpoint: EventConsumptionCheckpoint) -> None:
        if not isinstance(checkpoint, EventConsumptionCheckpoint):
            raise TypeError("checkpoint 必须是 EventConsumptionCheckpoint")
        self._ensure_open()
        try:
            async with self._database.transaction() as session:
                existing_row = await checkpoint_repository.select_checkpoint(
                    session, checkpoint.consumer_id, checkpoint.event_id
                )
                if existing_row is not None:
                    existing = self._from_row(existing_row)
                    if (
                        existing.run_id == checkpoint.run_id
                        and existing.sequence == checkpoint.sequence
                    ):
                        # Duplicate：业务效果已持久化，不重写。
                        return
                    raise EventConsumerError(
                        ConsumerErrorCode.CHECKPOINT_CONFLICT,
                        "Consumer checkpoint 冲突",
                    )
                await checkpoint_repository.insert_checkpoint(
                    session,
                    consumer_id=checkpoint.consumer_id,
                    event_id=checkpoint.event_id,
                    run_id=checkpoint.run_id,
                    sequence=checkpoint.sequence,
                    processed_at=checkpoint.processed_at,
                )
        except EventConsumerError:
            raise
        except PersistenceError:
            raise
        except IntegrityError:
            # 并发 duplicate：约束先于本次 SELECT 提交。用独立事务重读判定，
            # stale（同 event 不同 sequence/run）仍然是 typed conflict。
            existing = await self.get(
                checkpoint.consumer_id, checkpoint.event_id
            )
            if (
                existing is not None
                and existing.run_id == checkpoint.run_id
                and existing.sequence == checkpoint.sequence
            ):
                return
            raise EventConsumerError(
                ConsumerErrorCode.CHECKPOINT_CONFLICT,
                "Consumer checkpoint 冲突",
            ) from None
        except Exception as exc:
            raise EventConsumerError(
                ConsumerErrorCode.CHECKPOINT_STORE_FAILED,
                "PostgreSQL Checkpoint Store 写入失败",
            ) from exc

    async def read_progress(self, consumer_id, records):
        self._ensure_open()
        async with self._database.session() as session:
            return await checkpoint_repository.checkpoint_progress(
                session, consumer_id, records
            )

    async def save_progress(self, checkpoints):
        self._ensure_open()
        if not checkpoints:
            return 0
        async with self._database.transaction() as session:
            inserted = await checkpoint_repository.insert_checkpoints(session, checkpoints)
            failures = 0
            for point in checkpoints:
                if point.event_id not in inserted:
                    # 并发提交的同一事实允许重放。冲突只影响本项，不回滚其它 Run。
                    prior = await checkpoint_repository.select_checkpoint(
                        session, point.consumer_id, point.event_id
                    )
                    if prior is None or (prior.run_id, prior.sequence) != (point.run_id, point.sequence):
                        failures += 1
            return failures

    async def close(self) -> None:
        # Engine/Pool 的 Owner 是 application lifecycle，不是本 Store。
        self._closed = True

    @staticmethod
    def _from_row(row: object) -> EventConsumptionCheckpoint:
        processed_at = row.processed_at
        if not isinstance(processed_at, datetime):
            raise EventConsumerError(
                ConsumerErrorCode.CHECKPOINT_STORE_FAILED,
                "Checkpoint 记录结构损坏",
            )
        return EventConsumptionCheckpoint(
            consumer_id=str(row.consumer_id),
            event_id=str(row.event_id),
            run_id=str(row.run_id),
            sequence=int(row.sequence),
            processed_at=processed_at,
        )

    def _ensure_open(self) -> None:
        if self._closed:
            raise EventConsumerError(
                ConsumerErrorCode.CHECKPOINT_STORE_FAILED,
                "Checkpoint Store 已关闭",
            )


EventHandler = Callable[[JournalRecord], object | Awaitable[object]]


class IdempotentEventConsumer:
    """提供 Event ID 幂等消费基础，但不保证业务副作用 Exactly-once。

    Handler 成功后、Checkpoint 保存前仍存在崩溃窗口，因此 Handler 必须
    自身幂等，或未来与业务状态使用同一个事务。
    """

    def __init__(
        self,
        *,
        consumer_id: str,
        checkpoint_store: EventConsumptionCheckpointStore,
        handler: EventHandler,
    ) -> None:
        _require_text(consumer_id, "consumer_id")
        if not callable(handler):
            raise TypeError("handler 必须可调用")
        self.consumer_id = consumer_id
        self.checkpoint_store = checkpoint_store
        self.handler = handler

    async def consume(
        self, record: JournalRecord
    ) -> EventConsumptionStatus:
        if not isinstance(record, JournalRecord):
            raise TypeError("consume 只接受 JournalRecord")
        record.verify()
        lock = self.checkpoint_store.processing_lock(
            self.consumer_id, record.run_id
        )
        async with lock:
            existing = await resolve(
                self.checkpoint_store.get(self.consumer_id, record.event_id)
            )
            last = None if existing else await resolve(
                self.checkpoint_store.last_sequence(self.consumer_id, record.run_id)
            )
            point = await self._project(record, existing, last)
            if point is None:
                return EventConsumptionStatus.DUPLICATE
            await resolve(self.checkpoint_store.save(point))
            return EventConsumptionStatus.PROCESSED

    async def _project(self, record, existing, last):
        if existing is not None:
            if existing.run_id != record.run_id or existing.sequence != record.sequence:
                raise EventConsumerError(
                    ConsumerErrorCode.CHECKPOINT_CONFLICT,
                    "Duplicate Event 与既有 checkpoint 不一致",
                )
            return None
        if last is not None and record.sequence <= last:
            raise EventConsumerError(
                ConsumerErrorCode.OUT_OF_ORDER,
                "未知 Event 的 sequence 低于或等于消费进度",
            )
        result = self.handler(record)
        if inspect.isawaitable(result):
            await result
        return EventConsumptionCheckpoint(
            self.consumer_id, record.event_id, record.run_id, record.sequence, datetime.now(UTC)
        )

    async def consume_projections(self, records: list[JournalRecord]) -> tuple[int, int]:
        """单个观测投影按原序处理已就绪记录。失败只计数，不把失败项记为已消费。"""
        store = self.checkpoint_store
        duplicates = failures = 0
        if not isinstance(store, PostgresEventConsumptionCheckpointStore):
            for record in records:
                try:
                    duplicates += await self.consume(record) is EventConsumptionStatus.DUPLICATE
                except Exception:
                    failures += 1
            return duplicates, failures

        async with AsyncExitStack() as locks:
            for run_id in sorted({r.run_id for r in records}):
                await locks.enter_async_context(store.processing_lock(self.consumer_id, run_id))
            existing, progress = await store.read_progress(self.consumer_id, records)
            pending = []
            for record in records:
                try:
                    record.verify()
                    point = await self._project(
                        record, existing.get(record.event_id), progress.get(record.run_id)
                    )
                except Exception:
                    failures += 1
                    continue
                if point is None:
                    duplicates += 1
                    continue
                pending.append(point)
                existing[point.event_id] = point
                progress[point.run_id] = point.sequence
            failures += await store.save_progress(pending)
        return duplicates, failures
