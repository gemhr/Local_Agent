"""串行任务检查点与有序业务事件。"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0063_workflow_checkpoints"
down_revision = "0062_personal_runtime_dispatch"


def upgrade():
    op.add_column("workflow_runs", sa.Column("mode", sa.String(12), nullable=False, server_default="legacy"))
    op.add_column("workflow_runs", sa.Column("checkpoint", JSONB()))
    op.add_column("workflow_runs", sa.Column("deadline", sa.DateTime(timezone=True)))
    op.add_column("workflow_runs", sa.Column("lease_owner", sa.String(64)))
    op.add_column("workflow_runs", sa.Column("lease_until", sa.DateTime(timezone=True)))
    for key in ("fence", "revision"):
        op.add_column("workflow_runs", sa.Column(key, sa.BigInteger(), nullable=False, server_default="0"))
    op.create_check_constraint("ck_workflow_mode", "workflow_runs",
        "(mode='legacy' AND checkpoint IS NULL) OR "
        "(mode IN ('graph','dynamic') AND jsonb_typeof(checkpoint) IS NOT DISTINCT FROM 'object' AND deadline IS NOT NULL)")
    op.create_table("workflow_task_events",
        sa.Column("task_id", sa.String(36), sa.ForeignKey("workflow_runs.workflow_run_id"), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), primary_key=True),
        sa.Column("transition", sa.String(96), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("facts", JSONB(), nullable=False),
        sa.Column("platform_run_id", sa.String(36), unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("task_id", "transition"))


def downgrade():
    op.execute("LOCK TABLE workflow_versions, workflow_runs, workflow_task_events IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM workflow_runs WHERE mode <> 'legacy') "
                                    "OR EXISTS(SELECT FROM workflow_task_events) "
                                    "OR EXISTS(SELECT FROM workflow_versions WHERE definition_snapshot->>'mode'='graph')")):
        raise RuntimeError("存在任务检查点，禁止降级")
    op.drop_table("workflow_task_events")
    op.drop_constraint("ck_workflow_mode", "workflow_runs")
    for key in ("mode", "checkpoint", "deadline", "lease_owner", "lease_until", "fence", "revision"):
        op.drop_column("workflow_runs", key)
