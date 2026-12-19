"""个人设备持久派发和连接代际投递。"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0062_personal_runtime_dispatch"
down_revision = "0061_personal_runtime_devices"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("personal_runtime_devices", sa.Column("execution_profile", JSONB()))
    op.create_table(
        "personal_runtime_operations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.String(255), sa.ForeignKey("external_runtime_runs.run_id"), nullable=False, unique=True),
        sa.Column("device_id", sa.String(43), sa.ForeignKey("personal_runtime_devices.id"), nullable=False),
        sa.Column("binding_revision", sa.BigInteger(), nullable=False),
        sa.Column("request", JSONB(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True)),
        sa.Column("result_digest", sa.String(64)),
        sa.Column("result_text", sa.Text()),
        sa.Column("released_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_state", sa.String(24)),
    )
    op.create_index(
        "uq_personal_runtime_active_device", "personal_runtime_operations", ["device_id"],
        unique=True, postgresql_where=sa.text("released_at IS NULL"),
    )
    op.create_table(
        "personal_runtime_deliveries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("operation_id", sa.Uuid(), sa.ForeignKey("personal_runtime_operations.id"), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("acked_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("operation_id", "generation", "kind"),
    )


def downgrade():
    op.drop_table("personal_runtime_deliveries")
    op.drop_table("personal_runtime_operations")
    op.drop_column("personal_runtime_devices", "execution_profile")
