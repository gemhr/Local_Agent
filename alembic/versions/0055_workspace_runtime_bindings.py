"""持久化 Workspace 对受信 Runtime 目标的绑定。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0055_workspace_runtime_bindings"
down_revision = "0054_dsh_container_resources"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "workspace_runtime_bindings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("target_id", sa.String(64), nullable=False),
        sa.Column("target_revision", sa.String(64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("removed_at", sa.DateTime(timezone=True)),
        sa.Column("environment", JSONB()),
        sa.ForeignKeyConstraint(("space_id", "tenant_id"), ("spaces.id", "spaces.tenant_id")),
        sa.ForeignKeyConstraint(("owner_user_id", "tenant_id"), ("users.id", "users.tenant_id")),
    )
    op.create_index("ix_workspace_runtime_bindings_space", "workspace_runtime_bindings", ["space_id"])


def downgrade():
    op.drop_table("workspace_runtime_bindings")
