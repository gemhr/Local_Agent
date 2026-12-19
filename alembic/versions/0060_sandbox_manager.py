"""任务 Sandbox 资源准入与 Workspace 发布权威。"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0060_sandbox_manager"
down_revision = "0059_mcp_remote_operation"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sandbox_owners",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("deployment", sa.String(63), nullable=False),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("workspace_agent_submissions.run_id"), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("fence", sa.BigInteger(), nullable=False),
        sa.Column("current_snapshot", sa.Uuid()),
        sa.Column("queue_key", sa.String(255)),
        sa.Column("queued_at", sa.DateTime(timezone=True)),
        sa.Column("queue_until", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("deployment", "run_id", name="uq_sandbox_owner_run"),
    )
    op.create_index("ix_sandbox_owner_queue", "sandbox_owners", ["deployment", "queued_at"],
                    postgresql_where=sa.text("queue_until IS NOT NULL"))
    op.create_table(
        "sandbox_leases",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner", sa.Uuid(), sa.ForeignKey("sandbox_owners.id"), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("worker", sa.Uuid(), nullable=False),
        sa.Column("daemon", sa.String(128), nullable=False),
        sa.Column("fence_ack", sa.BigInteger(), nullable=False),
        sa.Column("container_id", sa.String(64)),
        sa.Column("create_intent", sa.Uuid(), nullable=False, unique=True),
        sa.Column("create_requested", sa.Boolean(), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("restore_snapshot", sa.Uuid()),
        sa.Column("safe_idle_since", sa.DateTime(timezone=True)),
        sa.Column("released_at", sa.DateTime(timezone=True)),
        sa.Column("reconcile_at", sa.DateTime(timezone=True)),
        sa.Column("reconcile_count", sa.Integer(), nullable=False),
        sa.Column("safe_error", sa.String(64)),
        sa.UniqueConstraint("owner", "generation", name="uq_sandbox_owner_generation"),
    )
    op.create_index("uq_sandbox_owner_live", "sandbox_leases", ["owner"], unique=True,
                    postgresql_where=sa.text("released_at IS NULL"))
    op.create_table(
        "sandbox_executions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("sandbox", sa.Uuid(), sa.ForeignKey("sandbox_leases.id"), nullable=False),
        sa.Column("owner", sa.Uuid(), sa.ForeignKey("sandbox_owners.id"), nullable=False),
        sa.Column("invocation", sa.String(255), nullable=False, unique=True),
        sa.Column("operation", sa.Uuid(), nullable=False, unique=True),
        sa.Column("fence", sa.BigInteger(), nullable=False),
        sa.Column("args_digest", sa.String(64), nullable=False),
        sa.Column("wire_digest", sa.String(64), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("receipt", JSONB),
        sa.Column("cancel_intent", sa.Uuid()),
        sa.Column("safe_error", sa.String(64)),
    )
    op.create_index("uq_sandbox_active_execution", "sandbox_executions", ["sandbox"], unique=True,
                    postgresql_where=sa.text("state IN ('RESERVED','SUBMITTED','QUIESCING','PUBLISHING','INDETERMINATE')"))
    op.create_table(
        "sandbox_snapshots",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner", sa.Uuid(), sa.ForeignKey("sandbox_owners.id"), nullable=False),
        sa.Column("sandbox", sa.Uuid(), sa.ForeignKey("sandbox_leases.id"), nullable=False),
        sa.Column("execution", sa.Uuid(), sa.ForeignKey("sandbox_executions.id"), nullable=False, unique=True),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("operation", sa.Uuid(), nullable=False),
        sa.Column("fence", sa.BigInteger(), nullable=False),
        sa.Column("parent", sa.Uuid()),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("store", sa.Uuid(), nullable=False),
        sa.Column("slot", sa.Integer(), nullable=False),
        sa.Column("wire_bytes", sa.Integer(), nullable=False),
        sa.Column("manifest_digest", sa.String(64), nullable=False),
        sa.Column("files", sa.Integer(), nullable=False),
        sa.Column("bytes", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("store", "slot", name="uq_sandbox_snapshot_store_slot"),
    )
    op.create_index("ix_sandbox_snapshot_owner_history", "sandbox_snapshots", ["owner", "version"])


def downgrade():
    for name in ("sandbox_snapshots", "sandbox_executions", "sandbox_leases", "sandbox_owners"):
        op.drop_table(name)
