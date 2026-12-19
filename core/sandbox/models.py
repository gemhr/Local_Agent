"""PostgreSQL Sandbox 管理及快照发布元数据。物理容器状态来自 Worker。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from core.persistence.models import PersistenceBase


class SandboxOwnerRow(PersistenceBase):
    __tablename__ = "sandbox_owners"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    deployment: Mapped[str] = mapped_column(String(63))
    run_id: Mapped[str] = mapped_column(ForeignKey("workspace_agent_submissions.run_id"), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(64))
    space_id: Mapped[UUID] = mapped_column(Uuid)
    user_id: Mapped[UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(32))
    generation: Mapped[int] = mapped_column(BigInteger, default=0)
    fence: Mapped[int] = mapped_column(BigInteger)
    current_snapshot: Mapped[UUID | None] = mapped_column(Uuid)
    queue_key: Mapped[str | None] = mapped_column(String(255))
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    queue_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("deployment", "run_id", name="uq_sandbox_owner_run"),
        Index("ix_sandbox_owner_queue", "deployment", "queued_at", postgresql_where=text("queue_until IS NOT NULL")),
    )


class SandboxLeaseRow(PersistenceBase):
    __tablename__ = "sandbox_leases"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    owner: Mapped[UUID] = mapped_column(ForeignKey("sandbox_owners.id"))
    generation: Mapped[int] = mapped_column(BigInteger)
    worker: Mapped[UUID] = mapped_column(Uuid)
    daemon: Mapped[str] = mapped_column(String(128))
    fence_ack: Mapped[int] = mapped_column(BigInteger, default=0)
    container_id: Mapped[str | None] = mapped_column(String(64))
    create_intent: Mapped[UUID] = mapped_column(Uuid, unique=True)
    create_requested: Mapped[bool] = mapped_column(default=False)
    state: Mapped[str] = mapped_column(String(24))
    restore_snapshot: Mapped[UUID | None] = mapped_column(Uuid)
    safe_idle_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reconcile_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reconcile_count: Mapped[int] = mapped_column(Integer, default=0)
    safe_error: Mapped[str | None] = mapped_column(String(64))
    __table_args__ = (
        UniqueConstraint("owner", "generation", name="uq_sandbox_owner_generation"),
        Index("uq_sandbox_owner_live", "owner", unique=True, postgresql_where=text("released_at IS NULL")),
    )


class SandboxExecutionRow(PersistenceBase):
    __tablename__ = "sandbox_executions"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    sandbox: Mapped[UUID] = mapped_column(ForeignKey("sandbox_leases.id"))
    owner: Mapped[UUID] = mapped_column(ForeignKey("sandbox_owners.id"))
    invocation: Mapped[str] = mapped_column(String(255), unique=True)
    operation: Mapped[UUID] = mapped_column(Uuid, unique=True)
    fence: Mapped[int] = mapped_column(BigInteger)
    args_digest: Mapped[str] = mapped_column(String(64))
    wire_digest: Mapped[str] = mapped_column(String(64))
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(24))
    receipt: Mapped[dict | None] = mapped_column(JSONB)
    cancel_intent: Mapped[UUID | None] = mapped_column(Uuid)
    safe_error: Mapped[str | None] = mapped_column(String(64))
    __table_args__ = (Index("uq_sandbox_active_execution", "sandbox", unique=True, postgresql_where=text(
        "state IN ('RESERVED','SUBMITTED','QUIESCING','PUBLISHING','INDETERMINATE')",
    )),)


class SandboxSnapshotRow(PersistenceBase):
    __tablename__ = "sandbox_snapshots"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    owner: Mapped[UUID] = mapped_column(ForeignKey("sandbox_owners.id"))
    sandbox: Mapped[UUID] = mapped_column(ForeignKey("sandbox_leases.id"))
    execution: Mapped[UUID] = mapped_column(ForeignKey("sandbox_executions.id"), unique=True)
    generation: Mapped[int] = mapped_column(BigInteger)
    operation: Mapped[UUID] = mapped_column(Uuid)
    fence: Mapped[int] = mapped_column(BigInteger)
    parent: Mapped[UUID | None] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer)
    store: Mapped[UUID] = mapped_column(Uuid)
    slot: Mapped[int] = mapped_column(Integer)
    wire_bytes: Mapped[int] = mapped_column(Integer)
    manifest_digest: Mapped[str] = mapped_column(String(64))
    files: Mapped[int] = mapped_column(Integer)
    bytes: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("store", "slot", name="uq_sandbox_snapshot_store_slot"),
        Index("ix_sandbox_snapshot_owner_history", "owner", "version"),
    )
