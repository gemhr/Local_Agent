"""个人 Runtime 设备身份与配对凭证。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0061_personal_runtime_devices"
down_revision = "0060_sandbox_manager"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "personal_runtime_devices",
        sa.Column("id", sa.String(43), primary_key=True),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("harness", sa.String(8), nullable=False),
        sa.Column("pair_digest", sa.String(64), unique=True),
        sa.Column("pair_expires_at", sa.DateTime(timezone=True)),
        sa.Column("credential_digest", sa.String(64), unique=True),
        sa.Column("credential_expires_at", sa.DateTime(timezone=True)),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(("space_id", "tenant_id"), ("spaces.id", "spaces.tenant_id")),
        sa.ForeignKeyConstraint(("owner_user_id", "tenant_id"), ("users.id", "users.tenant_id")),
        sa.CheckConstraint("harness IN ('OPENCODE', 'DSH')", name="ck_personal_runtime_device_harness"),
    )
    op.create_index("ix_personal_runtime_devices_space", "personal_runtime_devices", ["space_id"])
    op.add_column("workspace_agents", sa.Column("personal_runtime", JSONB(), nullable=True))


def downgrade():
    op.drop_column("workspace_agents", "personal_runtime")
    op.drop_table("personal_runtime_devices")
